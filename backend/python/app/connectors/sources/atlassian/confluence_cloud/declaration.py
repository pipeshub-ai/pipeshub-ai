"""What the Confluence Cloud connector declares about the records it writes (``connector_declaration``)."""

from __future__ import annotations

from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    FieldDeclaration,
    RecordTypeDeclaration,
    SourceField,
)
from app.models import content_state
from app.models.entities import RecordType

# Raised with any change to what the connector writes for a part declared below; that part's ``since`` takes it too.
CONFLUENCE_DECLARATION_VERSION = 1
# The version under which the connector first wrote ``content_state``, from the space listing's ``status``.
CONFLUENCE_CONTENT_STATE_SINCE = 1


def confluence_declaration() -> ConnectorDeclaration | None:
    """None while nothing writes ``content_state``: a declared field is a claim that the connector writes it."""
    if not content_state.CONTENT_STATE_WRITE:
        return None
    state = FieldDeclaration(
        "content_state", (SourceField("status", "Status"),), since=CONFLUENCE_CONTENT_STATE_SINCE,
    )
    return ConnectorDeclaration(
        version=CONFLUENCE_DECLARATION_VERSION,
        record_types=tuple(
            RecordTypeDeclaration(t.value, fields=(state,))
            for t in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST)
        ),
    )


__all__ = ["CONFLUENCE_CONTENT_STATE_SINCE", "CONFLUENCE_DECLARATION_VERSION", "confluence_declaration"]
