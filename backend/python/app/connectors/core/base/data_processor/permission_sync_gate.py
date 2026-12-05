"""Whether a connector may copy access from its source.

Copying who-can-see-what from a source is the paid line: without a licence key, a
company-wide connector is limited to its creator (``AccessLimit``, set by the
processor at sync start and by the registry at startup), and the access it holds is
left as it was until a full sync with a key has rewritten it. Storage and database
connectors read no access from their source, so they stay open to the whole company
either way, and personal connectors are owner-only in both editions.
"""

import time
import weakref
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import Connectors
from app.connectors.core.registry.connector_builder import ConnectorScope

# Written by the Node backend once it has checked the licence key: {"allowed": bool}.
PERMISSION_SYNC_LICENCE_KEY = "/services/licence/permissionSync"
LICENCE_MAX_AGE_SECONDS = 300
# The answer per config service, with when it was read. The config cache keeps no entry for a missing key, so without
# this every permission write (several per record) would read the store while no licence is configured.
_licence_answers: "weakref.WeakKeyDictionary[ConfigurationService, tuple[float, bool]]" = weakref.WeakKeyDictionary()

OPEN_CONNECTOR_TYPES = frozenset(c.value for c in (
    Connectors.S3, Connectors.MINIO, Connectors.CLOUDFLARE_R2, Connectors.GCS, Connectors.AZURE_BLOB, Connectors.AZURE_FILES,
    Connectors.SMB, Connectors.CIFS, Connectors.POSTGRESQL, Connectors.MARIADB, Connectors.SNOWFLAKE,
    Connectors.WEB, Connectors.RSS,
    # Not a source: collections, whose access is given in PipesHub itself.
    Connectors.KNOWLEDGE_BASE,
))


async def permission_sync_licensed(config_service: ConfigurationService) -> bool:
    """Whether the install is licensed, read at most once per ``LICENCE_MAX_AGE_SECONDS`` (a missing key included).
    A failed read raises and is not remembered: answered as "no key", it would count as licensed and copy source
    access again."""
    now = time.monotonic()
    answer = _licence_answers.get(config_service)
    if answer is not None and now - answer[0] <= LICENCE_MAX_AGE_SECONDS:
        return answer[1]
    value = await config_service.get_config(
        PERMISSION_SYNC_LICENCE_KEY, use_cache=True, raise_on_error=True, max_age_seconds=LICENCE_MAX_AGE_SECONDS
    )
    # shortcut: no key means licensed, so nothing changes before licence keys exist; the major release
    # that turns the check on makes a missing key mean "not licensed".
    licensed = not isinstance(value, dict) or value.get("allowed") is True
    _licence_answers[config_service] = (now, licensed)
    return licensed


def gated(app: dict[str, Any] | None) -> bool:
    """For an install without a licence: whether this connector (its app document) must not copy access from its
    source."""
    return (
        app is not None
        and str(app.get("scope") or "").lower() == ConnectorScope.TEAM.value
        and str(app.get("type") or "").upper() not in OPEN_CONNECTOR_TYPES
    )


# shortcut: placeholder until the price list sets the real number.
PERSONAL_CONNECTOR_CAP = 5

# Sources whose personal connectors bring in only the owner's own content (or no
# copied access at all), so the cap's reason does not apply. "LOCAL FS" is the
# registered name of the local-folder connector, not a Connectors value.
_UNCAPPED_PERSONAL_TYPES = OPEN_CONNECTOR_TYPES | {Connectors.LOCAL_REPO.value, "LOCAL FS"}


class PersonalConnectorCapReachedError(ValueError):
    """Shown to the user as is: it says what happened and what lifts the limit."""


#: What a person is told when the personal connector cap could not be checked (the API answers 503 with it).
PERSONAL_CAP_CHECK_FAILED = (
    "We couldn't check the limit on personal connectors just now, so this one was not added. "
    "Please try again in a moment."
)


class PersonalConnectorCapUnavailableError(Exception):
    """The cap could not be checked, so the connector was not created; trying again is the fix."""


def personal_cap_applies(connector_type: str) -> bool:
    return connector_type.upper() not in _UNCAPPED_PERSONAL_TYPES


def personal_cap_reached(created_by: str, apps_of_type: list[dict]) -> bool:
    """For an install without a licence: whether ``created_by`` may not add another
    personal connector of a type whose existing connectors are ``apps_of_type``.

    Someone who already has one may add another; installs already over the cap
    keep what they have.
    """
    owners = {
        app.get("createdBy")
        for app in apps_of_type
        if (app.get("scope") or "").lower() == ConnectorScope.PERSONAL.value and app.get("createdBy")
    }
    return created_by not in owners and len(owners) >= PERSONAL_CONNECTOR_CAP


# Written at connectors start-up for the Node licence check (N1): whether this install uses what a licence key pays
# for. Once licence enforcement is on, Node keeps the first answer and gives the install its upgrade grace when it is.
INSTALL_AFFECTED_KEY = "/services/licence/affected"


def install_affected(apps_by_org: Iterable[list[dict[str, Any]]]) -> dict[str, Any]:
    """Whether the install uses paid features, from each org's connector documents: a company-wide connector that copies
    access from its source (``gated``), or more people than ``PERSONAL_CONNECTOR_CAP`` with their own connector to one
    source, counted per org and including inactive connectors, as the cap counts them."""
    # shortcut: a gated connector counts whether or not it has copied any access yet; reading its stored permissions
    # would be exact, but the grace costs nothing for an install that turns out not to need it.
    team_connectors = 0
    over_cap: set[str] = set()
    for apps in apps_by_org:
        team_connectors += sum(1 for app in apps if gated(app))
        owners: dict[str, set[str]] = defaultdict(set)
        for app in apps:
            connector_type = str(app.get("type") or "")
            if (
                (app.get("scope") or "").lower() == ConnectorScope.PERSONAL.value
                and app.get("createdBy")
                and personal_cap_applies(connector_type)
            ):
                owners[connector_type.upper()].add(app["createdBy"])
        over_cap |= {connector_type for connector_type, people in owners.items() if len(people) > PERSONAL_CONNECTOR_CAP}
    return {
        "affected": bool(team_connectors or over_cap),
        "teamConnectors": team_connectors,
        "personalSourcesOverCap": sorted(over_cap),
    }
