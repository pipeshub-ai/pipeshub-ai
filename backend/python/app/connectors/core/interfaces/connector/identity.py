"""Identity namespaces: sources whose user ids name one account across several connectors.

A person a connector names by its own user id, with no email to go by, is stored under a source key. By default the
key is the connector's own (``"<connector id>:<source user id>"``), so two connectors that name the same account make
two person nodes. A namespace replaces the connector id with its name (``"<namespace>:<source user id>"``) for every
connector in it, so they share one node.

A namespace is registered only on the source's own statement that its ids are global across those connectors, with a
test that cites it (``tests/unit/connectors/core/test_identity_namespaces.py``). A wrong merge is worse than a split:
people are never merged by name, or by email plus name, here or anywhere.
"""

from __future__ import annotations

from app.config.constants.arangodb import Connectors

ATLASSIAN_CLOUD = "atlassian-cloud"

# Atlassian Cloud: an account id is the user's one identity across every Atlassian Cloud product and site. Data Center
# ids are per server and stay per connector.
IDENTITY_NAMESPACES: dict[str, frozenset[str]] = {
    ATLASSIAN_CLOUD: frozenset({
        Connectors.JIRA.value, Connectors.JIRA_CLOUD_PERSONAL.value, Connectors.CONFLUENCE.value,
    }),
}

_NAMESPACE_OF: dict[str, str] = {name: ns for ns, names in IDENTITY_NAMESPACES.items() for name in names}


def identity_namespace(connector_name: object) -> str | None:
    """The namespace of a connector type (a ``Connectors`` member or its value), or None for one in no namespace."""
    return _NAMESPACE_OF.get(str(getattr(connector_name, "value", connector_name) or ""))


def legacy_source_key(connector_id: str, source_id: str) -> str:
    """The per-connector key every person was stored under before its connector joined a namespace."""
    return f"{connector_id}:{source_id}"


def person_source_key(connector_name: object, connector_id: str, source_id: str) -> str:
    """The key a person a connector names by ``source_id`` is stored under."""
    namespace = identity_namespace(connector_name)
    return f"{namespace}:{source_id}" if namespace else legacy_source_key(connector_id, source_id)


def connectors_in(namespace: str) -> frozenset[str]:
    """The connector types of ``namespace``."""
    return IDENTITY_NAMESPACES[namespace]
