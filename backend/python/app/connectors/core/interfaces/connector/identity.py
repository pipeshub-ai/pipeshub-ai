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

# Internal source keys start with ``~``, which no connector id and no namespace does: a per-connector key for an id that is
# not an account id here, and the key of a person the merge job has folded (``graph_db/common/people_merge.py``).
LOCAL_KEY_PREFIX = "~local:"

_NAMESPACE_OF: dict[str, str] = {name: ns for ns, names in IDENTITY_NAMESPACES.items() for name in names}


def identity_namespace(connector_name: object) -> str | None:
    """The namespace of a connector type (a ``Connectors`` member or its value), or None for one in no namespace."""
    return _NAMESPACE_OF.get(str(getattr(connector_name, "value", connector_name) or ""))


def legacy_source_key(connector_id: str, source_id: str) -> str:
    """The per-connector key every person was stored under before its connector joined a namespace."""
    return f"{connector_id}:{source_id}"


def local_source_key(connector_id: str, source_id: str) -> str:
    """The key of a person that a connector in a namespace names by an id that is not the namespace's account id (a
    fallback id read from another field). Per connector, and outside every key range the people merge job reads, so
    the job never folds it into an account it may not be."""
    return f"{LOCAL_KEY_PREFIX}{connector_id}:{source_id}"


def person_source_key(connector_name: object, connector_id: str, source_id: str, *, account_id: bool = True) -> str:
    """The key a person a connector names by ``source_id`` is stored under. ``account_id`` is False when the connector
    read the id from a field other than the source's account id: in a namespace that id keeps a per-connector key."""
    namespace = identity_namespace(connector_name)
    if namespace is None:
        return legacy_source_key(connector_id, source_id)
    return f"{namespace}:{source_id}" if account_id else local_source_key(connector_id, source_id)


def person_source_keys(connector_name: object, connector_id: str, source_id: str) -> tuple[str, ...]:
    """Every key a person the connector names by ``source_id`` may be stored under: its key now, the connector's own key
    from before it joined a namespace (until the people merge job re-keys it), and the per-connector key of an id read
    from another field."""
    return tuple(dict.fromkeys((
        person_source_key(connector_name, connector_id, source_id),
        legacy_source_key(connector_id, source_id),
        local_source_key(connector_id, source_id),
    )))


def source_id_of_key(connector_name: object, connector_id: str, source_key: str) -> str | None:
    """The source id a person's key stores for this connector (``person_source_keys`` read back); None for a key of
    another connector, or of a person the merge job has folded."""
    namespace = identity_namespace(connector_name)
    prefixes = [local_source_key(connector_id, ""), legacy_source_key(connector_id, "")]
    if namespace is not None:
        prefixes.append(f"{namespace}:")
    for prefix in prefixes:
        if source_key.startswith(prefix) and len(source_key) > len(prefix):
            return source_key[len(prefix):]
    return None


def connectors_in(namespace: str) -> frozenset[str]:
    """The connector types of ``namespace``."""
    return IDENTITY_NAMESPACES[namespace]
