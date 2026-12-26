"""The roles that may delete a synced record at a person's request, for every graph store."""
from collections.abc import Iterable

from app.config.constants.arangodb import Connectors

_DELETE_ROLES = {
    Connectors.GOOGLE_DRIVE.value: ("OWNER", "WRITER", "FILEORGANIZER"),
    Connectors.GOOGLE_MAIL.value: ("OWNER", "WRITER"),
    Connectors.OUTLOOK.value: ("OWNER",),
    Connectors.OUTLOOK_INDIVIDUAL.value: ("OWNER",),
    Connectors.LOCAL_FS.value: ("OWNER",),
}
_DEFAULT_DELETE_ROLES = ("OWNER", "WRITER")


def may_delete(connector_name: str, roles: Iterable[str | None]) -> bool:
    return not set(roles).isdisjoint(_DELETE_ROLES.get(connector_name, _DEFAULT_DELETE_ROLES))
