"""Which of a connector's records can hold one of its attribute keys.

A key applies to its connector's records (``AttributeDefinition.connector_id``), and only to those of the record types
the connector writes values on (``KEY_RECORD_TYPES``): a Jira field is held by an issue, never by its attachment or a
comment. Some connectors also name a narrower scope in the key itself. A record of the connector outside either cannot
hold the key: it is neither ``missing`` it nor holding a value, and not unknown. The key-named scopes, both read from the
key and the record query row alone:

- the record's parent at its source, named by the key's first field-id part: a Notion property belongs to one data
  source (``<connector id>/<data source id>:<property id>``), and a row of another data source, or a page that is no row,
  cannot hold it. The row carries the parent as ``externalParentId``;
- the record's type, named by the sObject the field id begins with: a Salesforce ``Case.Region__c`` is held only by a
  case, never by a task or an opportunity;
- the record's repository, named by the field id: a GitHub label key is one repository's labels
  (``<connector id>/labels:<repository id>``), held only by an issue filed in that repository. The row carries the record's
  group at the source as ``externalGroupId`` (``<repository id>-work-items`` for an issue);
- the record's group at the source itself, named by the key's first field-id part: a SharePoint library column is one
  library's (``<connector id>/<drive id>:<column name>``), held only by a file of that library, whose ``externalGroupId``
  is the drive id.

A connector whose field ids name no narrower scope is pinned in ``KEYS_CONNECTOR_WIDE`` with the reason.

Inside that, a definition may narrow further with stored applicability contexts (``AttributeDefinition.applicability``,
judged against ``applicability_subject``): they only ever narrow, never widen, what the tables here allow.

A connector whose items carry whatever fields their sender gives them (``KEYS_FOR_EVERY_RECORD``) has keys that apply
to every record of the connector. Every connector that writes ``Record.source_attributes`` is in one of these tables
(a guard test holds it). Nothing here is stored: the code and the key say it.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.models.entities import RecordType
from app.modules.attributes.definition import ApplicabilityContext
from app.modules.attributes.keys import InvalidKey, parse_key

if TYPE_CHECKING:
    from collections.abc import Mapping

#: The row key that holds the record's parent at its source (``Record.parent_external_record_id``).
PARENT_ROW_KEY = "externalParentId"
#: Connectors whose keys' first field-id part is the external id of the parent every record holding the key has.
KEYS_SCOPED_BY_PARENT: frozenset[str] = frozenset({Connectors.NOTION.value, Connectors.NOTION_PERSONAL.value})
#: Connectors whose field ids begin with the source's object type (``<sObject>.<field>``), to the record type a record of
#: that object is stored as. An object not listed holds no record the key could apply to.
KEYS_SCOPED_BY_OBJECT: Mapping[str, Mapping[str, str]] = MappingProxyType({
    Connectors.SALESFORCE.value: MappingProxyType({
        "Opportunity": RecordType.DEAL.value, "Case": RecordType.CASE.value, "Task": RecordType.TASK.value,
    }),
})
#: The row key that holds the record's group at the source (``Record.external_record_group_id``).
GROUP_ROW_KEY = "externalGroupId"
#: Connectors whose keys' first field-id part is the id of the repository every record holding the key is filed in: a
#: record's group at the source is ``<repository id><suffix>`` for one of the repository's groups.
KEYS_SCOPED_BY_REPOSITORY: frozenset[str] = frozenset({Connectors.GITHUB.value})
#: Connectors whose keys' first field-id part is the record's group at the source (``externalGroupId``) itself.
KEYS_SCOPED_BY_GROUP: frozenset[str] = frozenset({Connectors.SHAREPOINT_ONLINE.value})
_REPOSITORY_GROUP_SUFFIXES = ("-work-items", "-pull-requests", "-code-repository")
# The key's kind part before the repository id: ``<connector id>/labels:<repository id>``.
_REPOSITORY_KEY_KIND = "labels"
#: Connectors whose field ids name no scope narrower than the connector, and why. A key of theirs applies to every
#: record of the connector's value types; anything narrower is a stored applicability context, never read from the key.
KEYS_CONNECTOR_WIDE: Mapping[str, str] = MappingProxyType({
    **dict.fromkeys(
        (Connectors.JIRA.value, Connectors.JIRA_PERSONAL.value, Connectors.JIRA_CLOUD_PERSONAL.value),
        "a custom field id is the site's; the projects and issue types it is used in are its field contexts",
    ),
    Connectors.ZENDESK.value: "a ticket field id is the account's; the forms that show it are not in the key",
    Connectors.LINEAR.value: "a label group id is the workspace's; a team's group names its team only in the catalog",
    Connectors.CUSTOM_SOURCE.value: "an item holds the fields its sender gave it, whatever its type",
})
#: Connectors to the record types they write ``source_attributes`` on. A record of another type holds none of the
#: connector's keys. JIRA PERSONAL is the name Jira Cloud personal records synced before its rename still carry.
KEY_RECORD_TYPES: Mapping[str, frozenset[RecordType]] = MappingProxyType({
    **dict.fromkeys(
        (Connectors.JIRA.value, Connectors.JIRA_PERSONAL.value, Connectors.JIRA_CLOUD_PERSONAL.value),
        frozenset({RecordType.TICKET}),
    ),
    Connectors.ZENDESK.value: frozenset({RecordType.TICKET}),
    Connectors.LINEAR.value: frozenset({RecordType.TICKET}),
    # Issues only: a pull request's labels are its own field, never an attribute value.
    Connectors.GITHUB.value: frozenset({RecordType.TICKET}),
    # A library's columns are its files' and folders'; pages, lists and list items are other records.
    Connectors.SHAREPOINT_ONLINE.value: frozenset({RecordType.FILE}),
})
#: Connectors whose keys apply to every one of their records: a custom source item holds the fields its sender gave it,
#: whatever its type.
KEYS_FOR_EVERY_RECORD: frozenset[str] = frozenset({Connectors.CUSTOM_SOURCE.value})
_OBJECT_SEPARATOR = "."
# Rows carry the type's value; an enum member's hash is its name's, which need not be its value's.
_TYPE_VALUES = {name: frozenset(t.value for t in types) for name, types in KEY_RECORD_TYPES.items()}


def in_key_scope(connector_name: str, key: str, row: Mapping[str, Any]) -> bool:
    """Whether ``row``, a record of the key's own connector, is of a type the connector writes values on and lies in the
    scope ``key`` names. True for a connector that names neither. A key that does not parse names no scope a record could
    be shown to be in."""
    types = _TYPE_VALUES.get(connector_name)
    if types is not None and row.get("recordType") not in types:
        return False
    by_object = KEYS_SCOPED_BY_OBJECT.get(connector_name)
    if connector_name not in KEYS_SCOPED_BY_PARENT and connector_name not in KEYS_SCOPED_BY_REPOSITORY \
            and connector_name not in KEYS_SCOPED_BY_GROUP and by_object is None:
        return True
    try:
        parts = parse_key(key).parts
    except InvalidKey:
        return False
    first = parts[0]
    if connector_name in KEYS_SCOPED_BY_REPOSITORY:
        repository = parts[1] if len(parts) == 2 and first == _REPOSITORY_KEY_KIND else ""
        group = str(row.get(GROUP_ROW_KEY) or "")
        return bool(repository) and any(group == repository + suffix for suffix in _REPOSITORY_GROUP_SUFFIXES)
    if connector_name in KEYS_SCOPED_BY_GROUP:
        return len(parts) == 2 and bool(first) and row.get(GROUP_ROW_KEY) == first
    if by_object is not None:
        sobject, sep, _ = first.partition(_OBJECT_SEPARATOR)
        return bool(sep) and by_object.get(sobject) == row.get("recordType")
    return row.get(PARENT_ROW_KEY) == first



def applicability_subject(row: Mapping[str, Any]) -> ApplicabilityContext:
    """The record query row as the subject a stored applicability context is judged against: its connector and its
    record group, both from the row alone. No store's row carries the source's own type of a record (a Jira issue type)
    or its form yet, so a context naming either reads unknown, never out."""
    group = row.get("recordGroupId")
    connector = row.get("connectorId")
    return ApplicabilityContext(connector=str(connector) if connector else None,
                                record_group=str(group) if group else None)


__all__ = [
    "applicability_subject",
    "GROUP_ROW_KEY",
    "KEYS_CONNECTOR_WIDE",
    "KEYS_FOR_EVERY_RECORD",
    "KEYS_SCOPED_BY_GROUP",
    "KEYS_SCOPED_BY_OBJECT",
    "KEYS_SCOPED_BY_PARENT",
    "KEYS_SCOPED_BY_REPOSITORY",
    "KEY_RECORD_TYPES",
    "PARENT_ROW_KEY",
    "in_key_scope",
]
