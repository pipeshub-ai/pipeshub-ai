"""Which of a connector's records can hold one of its attribute keys.

A key applies to its connector's records (``AttributeDefinition.connector_id``). Some connectors name a narrower scope
in the key itself, and a record of the connector outside it cannot hold the key: it is neither ``missing`` it nor holding
a value, and not unknown. Two such scopes, both read from the key and the record query row alone:

- the record's parent at its source, named by the key's first field-id part: a Notion property belongs to one data
  source (``<connector id>/<data source id>:<property id>``), and a row of another data source, or a page that is no row,
  cannot hold it. The row carries the parent as ``externalParentId``;
- the record's type, named by the sObject the field id begins with: a Salesforce ``Case.Region__c`` is held only by a
  case, never by a task or an opportunity.

Every other connector's key applies to every record of the connector. Nothing here is stored: the key says it.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.models.entities import RecordType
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
_OBJECT_SEPARATOR = "."


def in_key_scope(connector_name: str, key: str, row: Mapping[str, Any]) -> bool:
    """Whether ``row``, a record of the key's own connector, lies in the scope ``key`` names. True for a connector that
    names none. A key that does not parse names no scope a record could be shown to be in."""
    by_object = KEYS_SCOPED_BY_OBJECT.get(connector_name)
    if connector_name not in KEYS_SCOPED_BY_PARENT and by_object is None:
        return True
    try:
        first = parse_key(key).parts[0]
    except InvalidKey:
        return False
    if by_object is not None:
        sobject, sep, _ = first.partition(_OBJECT_SEPARATOR)
        return bool(sep) and by_object.get(sobject) == row.get("recordType")
    return row.get(PARENT_ROW_KEY) == first


__all__ = ["KEYS_SCOPED_BY_OBJECT", "KEYS_SCOPED_BY_PARENT", "PARENT_ROW_KEY", "in_key_scope"]
