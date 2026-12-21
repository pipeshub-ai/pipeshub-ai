"""Whether a connector instance (an app node) is still served: not being deleted, and not hidden while it is off.

A connector delete marks its app ``status`` DELETING before anything else goes. Every query that hides such a connector
(the name check) builds its clause here, so "deleting" means the same on ArangoDB, Neo4j and PostgreSQL, as
``record_visibility`` does for a record in the trash.

The connector gate admits only a *served* app (``is_app_served`` and its three clauses). A connector's records stay
served while it is off unless its setting ``recordsWhenOff`` says hide, and then only for the off states the owner chose:

- an admin turned it off (``adminOffAt`` set by the toggle, cleared by turning it on): hidden at once;
- its credentials were found revoked (``credentialsRevokedAt``, set when token refresh gives up, cleared by a successful
  sign-in): served for ``REVOKED_GRACE_MS``, then hidden until it signs in again;
- turned off for a configuration save: no marker is written, so it is never hidden for that.

``isActive`` is not read: four writers set it false for different reasons, and only the reason says whether to hide.

The setting: absent is "keep" (connectors made before the setting existed keep serving until an admin changes it; a new
connector is created with "hide"); exactly "keep" is keep; anything else, including a value that cannot be read, is
"hide". A marker that is not a number hides too. So an unknown state fails closed.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING

if TYPE_CHECKING:
    from collections.abc import Mapping

RECORDS_WHEN_OFF = "recordsWhenOff"
ADMIN_OFF_AT = "adminOffAt"
CREDENTIALS_REVOKED_AT = "credentialsRevokedAt"
KEEP_WHEN_OFF = "keep"
HIDE_WHEN_OFF = "hide"
RECORDS_WHEN_OFF_VALUES = (KEEP_WHEN_OFF, HIDE_WHEN_OFF)
REVOKED_GRACE_MS = 24 * 60 * 60 * 1000


def is_app_deleting(app: Mapping[str, Any] | None) -> bool:
    """The Python form, for an app document read from any backend (``None``: no app)."""
    return app is not None and app.get("status") == APP_STATUS_DELETING


def records_when_off(app: Mapping[str, Any] | None) -> str:
    """The app's setting as the gate reads it: absent is keep, exactly "keep" is keep, anything else hide."""
    value = (app or {}).get(RECORDS_WHEN_OFF)
    return KEEP_WHEN_OFF if value is None or value == KEEP_WHEN_OFF else HIDE_WHEN_OFF


def is_app_served(app: Mapping[str, Any] | None, now_ms: int | None = None) -> bool:
    """The Python form of the gate's app test. ``None`` (no app, or one that could not be read) is not served."""
    if app is None or is_app_deleting(app):
        return False
    if records_when_off(app) == KEEP_WHEN_OFF:
        return True
    if app.get(ADMIN_OFF_AT) is not None:
        return False
    revoked = app.get(CREDENTIALS_REVOKED_AT)
    if revoked is None:
        return True
    if isinstance(revoked, bool) or not isinstance(revoked, (int, float)):
        return False
    now = int(time.time() * 1000) if now_ms is None else now_ms
    return revoked > now - REVOKED_GRACE_MS


def aql_app_not_deleting(var: str) -> str:
    return f'{var}.status != "{APP_STATUS_DELETING}"'


def cypher_app_not_deleting(var: str) -> str:
    # `<>` alone is null for a node without a status, and WHERE drops null.
    return f"coalesce({var}.status, '') <> '{APP_STATUS_DELETING}'"


def sql_app_not_deleting(alias: str) -> str:
    """For a ``graph.nodes`` row."""
    return f"coalesce({alias}.doc->>'status', '') <> '{APP_STATUS_DELETING}'"


# The served clauses read the store's clock (ms): the grace is a day, so skew against the writer's clock does not matter.
def aql_app_served(var: str) -> str:
    return (
        f'({aql_app_not_deleting(var)} AND ({var}.{RECORDS_WHEN_OFF} == null OR {var}.{RECORDS_WHEN_OFF} == "{KEEP_WHEN_OFF}"'
        f" OR ({var}.{ADMIN_OFF_AT} == null AND ({var}.{CREDENTIALS_REVOKED_AT} == null"
        f" OR (IS_NUMBER({var}.{CREDENTIALS_REVOKED_AT}) AND {var}.{CREDENTIALS_REVOKED_AT} > DATE_NOW() - {REVOKED_GRACE_MS})))))"
    )


def cypher_app_served(var: str) -> str:
    # A revoked time that is not a number compares as null, and WHERE drops null: hidden.
    return (
        f"({cypher_app_not_deleting(var)} AND (coalesce({var}.{RECORDS_WHEN_OFF}, '{KEEP_WHEN_OFF}') = '{KEEP_WHEN_OFF}'"
        f" OR ({var}.{ADMIN_OFF_AT} IS NULL AND ({var}.{CREDENTIALS_REVOKED_AT} IS NULL"
        f" OR {var}.{CREDENTIALS_REVOKED_AT} > timestamp() - {REVOKED_GRACE_MS}))))"
    )


def sql_app_served(alias: str) -> str:
    """For a ``graph.nodes`` row. A JSON null reads as SQL NULL through ``->>``; the CASE keeps a revoked time that is not a number from being cast."""
    doc = f"{alias}.doc"
    return (
        f"({sql_app_not_deleting(alias)} AND (coalesce({doc}->>'{RECORDS_WHEN_OFF}', '{KEEP_WHEN_OFF}') = '{KEEP_WHEN_OFF}'"
        f" OR ({doc}->>'{ADMIN_OFF_AT}' IS NULL AND ({doc}->>'{CREDENTIALS_REVOKED_AT}' IS NULL"
        f" OR CASE WHEN jsonb_typeof({doc}->'{CREDENTIALS_REVOKED_AT}') = 'number'"
        f" THEN ({doc}->>'{CREDENTIALS_REVOKED_AT}')::numeric > extract(epoch FROM now()) * 1000 - {REVOKED_GRACE_MS} ELSE false END))))"
    )
