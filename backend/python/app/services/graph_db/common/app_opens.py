"""Whether an App opens every record of it to whoever passes its gate: the one spelling, per store, that every reader uses.

A knowledge base does, and a connector declared ``APP_LEVEL``. Not a connector limited to its creator (``AccessLimit.CREATOR``),
whatever model is stored with the limit: the limit adds no reader, so each record is checked as for a record-level connector.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import AccessLimit, Connectors, PermissionModel

if TYPE_CHECKING:
    from collections.abc import Mapping

_LEVEL, _CREATOR, _KB = PermissionModel.APP_LEVEL.value, AccessLimit.CREATOR.value, Connectors.KNOWLEDGE_BASE.value


def is_app_level(app: Mapping[str, Any]) -> bool:
    """Whether this App document counts as an app-level connector now."""
    return app.get("permissionModel") == _LEVEL and app.get("accessLimit") != _CREATOR


def app_opens(app: Mapping[str, Any]) -> bool:
    return app.get("type") == _KB or is_app_level(app)


def cypher_app_level(a: str) -> str:
    return f"(coalesce({a}.permissionModel, '') = '{_LEVEL}' AND coalesce({a}.accessLimit, '') <> '{_CREATOR}')"


def cypher_app_opens(a: str) -> str:
    return f"({cypher_app_level(a)} OR {a}.type = '{_KB}')"


def aql_app_level(a: str) -> str:
    return f'({a}.permissionModel == "{_LEVEL}" AND {a}.accessLimit != "{_CREATOR}")'


def aql_app_opens(a: str) -> str:
    return f'({aql_app_level(a)} OR {a}.type == "{_KB}")'
