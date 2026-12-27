"""Whether a connector instance (an app node) is still served: not being deleted, and not hidden while it is off.

A connector delete marks its app ``status`` DELETING before anything else goes. Every query that hides such a connector
(the name check) builds its clause here, so "deleting" means the same on ArangoDB, Neo4j and PostgreSQL, as
``record_visibility`` does for a record in the trash.

The connector gate admits only a *served* app (``is_app_served`` and its three clauses). A connector's records stay
served while it is off unless its setting ``recordsWhenOff`` says hide, and then only for the off states the owner chose:

- an admin turned it off (``adminOffAt`` set by the toggle, cleared by turning it on): hidden at once;
- its credentials were found revoked (``credentialsRevokedAt``, set when token refresh gives up, cleared by a successful
  sign-in): served for ``REVOKED_GRACE_MS``, then hidden until it signs in again;
- turned off for a configuration save (``configSaveOffAt``, set by the toggle's ``forConfigSave`` off, cleared by turning it
  on): served for ``CONFIG_SAVE_GRACE_MS``, then hidden as an admin's off is. A save that was abandoned (the tab closed, the
  save failed) leaves the connector off, and that off then hides like any other. Read here, at every read, so nothing has
  to fire at the end of the window, and a restart cannot lose it.

Turning a connector on clears both markers only after its ``appEnabled`` event is published (the toggle in
``connectors/api/router.py``): a turn-on whose handoff fails leaves the records hidden.

Mixed versions: a reader from before this gate ignores all of these fields and serves an off connector's records. During a
rollback or a rollout that runs both versions, records of a hidden connector can be read through an older node until every
node runs this version.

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
CONFIG_SAVE_OFF_AT = "configSaveOffAt"
KEEP_WHEN_OFF = "keep"
HIDE_WHEN_OFF = "hide"
RECORDS_WHEN_OFF_VALUES = (KEEP_WHEN_OFF, HIDE_WHEN_OFF)
REVOKED_GRACE_MS = 24 * 60 * 60 * 1000
# Saving a configuration takes an admin a few minutes in the panel, including a sign-in on the source; thirty covers a slow
# one with room to spare. Past it the save is taken as abandoned and the off as meant, so records hide within half an hour.
CONFIG_SAVE_GRACE_MS = 30 * 60 * 1000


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
    now = int(time.time() * 1000) if now_ms is None else now_ms
    return _within(app.get(CREDENTIALS_REVOKED_AT), now - REVOKED_GRACE_MS) and _within(
        app.get(CONFIG_SAVE_OFF_AT), now - CONFIG_SAVE_GRACE_MS,
    )


def is_only_off(app: Mapping[str, Any]) -> bool:
    """An app that is not served because it is off or signed out, and is served again once that ends. False for one that is
    served, that is being deleted, or whose setting or markers cannot be read."""
    readable = app.get(RECORDS_WHEN_OFF) in (None, *RECORDS_WHEN_OFF_VALUES) and all(
        marked is None or (isinstance(marked, (int, float)) and not isinstance(marked, bool))
        for marked in (app.get(ADMIN_OFF_AT), app.get(CREDENTIALS_REVOKED_AT), app.get(CONFIG_SAVE_OFF_AT))
    )
    return readable and not is_app_deleting(app) and not is_app_served(app)


def _within(marked: Any, since: int) -> bool:  # noqa: ANN401
    """No marker, or one set after ``since``. A marker that is not a number fails closed."""
    if marked is None:
        return True
    if isinstance(marked, bool) or not isinstance(marked, (int, float)):
        return False
    return marked > since


def aql_app_not_deleting(var: str) -> str:
    return f'{var}.status != "{APP_STATUS_DELETING}"'


def cypher_app_not_deleting(var: str) -> str:
    # `<>` alone is null for a node without a status, and WHERE drops null.
    return f"coalesce({var}.status, '') <> '{APP_STATUS_DELETING}'"


def sql_app_not_deleting(alias: str) -> str:
    """For a ``graph.nodes`` row."""
    return f"coalesce({alias}.doc->>'status', '') <> '{APP_STATUS_DELETING}'"


# The served clauses read the store's clock (ms) against a time the API's clock wrote: skew of a few seconds moves the
# end of the half-hour configuration-save window by as much, which does not matter for it.
def aql_app_served(var: str) -> str:
    def within(field: str, grace_ms: int) -> str:
        return f"({var}.{field} == null OR (IS_NUMBER({var}.{field}) AND {var}.{field} > DATE_NOW() - {grace_ms}))"

    return (
        f'({aql_app_not_deleting(var)} AND ({var}.{RECORDS_WHEN_OFF} == null OR {var}.{RECORDS_WHEN_OFF} == "{KEEP_WHEN_OFF}"'
        f" OR ({var}.{ADMIN_OFF_AT} == null AND {within(CREDENTIALS_REVOKED_AT, REVOKED_GRACE_MS)}"
        f" AND {within(CONFIG_SAVE_OFF_AT, CONFIG_SAVE_GRACE_MS)})))"
    )


def cypher_app_served(var: str) -> str:
    # A marked time that is not a number compares as null, and WHERE drops null: hidden.
    def within(field: str, grace_ms: int) -> str:
        return f"({var}.{field} IS NULL OR {var}.{field} > timestamp() - {grace_ms})"

    return (
        f"({cypher_app_not_deleting(var)} AND (coalesce({var}.{RECORDS_WHEN_OFF}, '{KEEP_WHEN_OFF}') = '{KEEP_WHEN_OFF}'"
        f" OR ({var}.{ADMIN_OFF_AT} IS NULL AND {within(CREDENTIALS_REVOKED_AT, REVOKED_GRACE_MS)}"
        f" AND {within(CONFIG_SAVE_OFF_AT, CONFIG_SAVE_GRACE_MS)})))"
    )


def sql_app_served(alias: str) -> str:
    """For a ``graph.nodes`` row. A JSON null reads as SQL NULL through ``->>``; the CASE keeps a marked time that is not a number from being cast."""
    doc = f"{alias}.doc"

    def within(field: str, grace_ms: int) -> str:
        return (
            f"({doc}->>'{field}' IS NULL OR CASE WHEN jsonb_typeof({doc}->'{field}') = 'number'"
            f" THEN ({doc}->>'{field}')::numeric > extract(epoch FROM now()) * 1000 - {grace_ms} ELSE false END)"
        )

    return (
        f"({sql_app_not_deleting(alias)} AND (coalesce({doc}->>'{RECORDS_WHEN_OFF}', '{KEEP_WHEN_OFF}') = '{KEEP_WHEN_OFF}'"
        f" OR ({doc}->>'{ADMIN_OFF_AT}' IS NULL AND {within(CREDENTIALS_REVOKED_AT, REVOKED_GRACE_MS)}"
        f" AND {within(CONFIG_SAVE_OFF_AT, CONFIG_SAVE_GRACE_MS)})))"
    )
