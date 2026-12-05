"""Whether a connector instance (an app node) is still served: not being deleted.

A connector delete marks its app ``status`` DELETING before anything else goes. Every query that hides such a connector
(the name check, the access gate) builds its clause here, so "deleting" means the same on ArangoDB, Neo4j and
PostgreSQL, as ``record_visibility`` does for a record in the trash.
"""

from collections.abc import Mapping
from typing import Any

from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING


def is_app_deleting(app: Mapping[str, Any] | None) -> bool:
    """The Python form, for an app document read from any backend (``None``: no app)."""
    return app is not None and app.get("status") == APP_STATUS_DELETING


def aql_app_not_deleting(var: str) -> str:
    return f'{var}.status != "{APP_STATUS_DELETING}"'


def cypher_app_not_deleting(var: str) -> str:
    # `<>` alone is null for a node without a status, and WHERE drops null.
    return f"coalesce({var}.status, '') <> '{APP_STATUS_DELETING}'"


def sql_app_not_deleting(alias: str) -> str:
    """For a ``graph.nodes`` row."""
    return f"coalesce({alias}.doc->>'status', '') <> '{APP_STATUS_DELETING}'"
