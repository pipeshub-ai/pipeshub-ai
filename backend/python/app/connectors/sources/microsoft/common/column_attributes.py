"""A document library's own columns as attribute catalog entries and file record attribute values.

Every name and type below is the one Microsoft Graph's v1.0 metadata (https://graph.microsoft.com/v1.0/$metadata) gives:
``columnDefinition`` and its facet types, ``drive.list``, ``list.columns``, ``driveItem.listItem``, ``listItem.fields``
(``fieldValueSet``, an open type: its properties are the library's column names).

A library's columns (https://learn.microsoft.com/en-us/graph/api/resources/columndefinition) are read once per library
per sync through ``GET /drives/{drive-id}/list/columns``; a file's values come with the delta listing the sync already
pages through, expanded as ``listItem($expand=fields)`` (delta "supports the $select, $expand, and $top OData query
parameters", https://learn.microsoft.com/en-us/graph/api/driveitem-delta), so no request is made per file.

A column's ``name`` is "the API-facing name of the column as it appears in the fields on a listItem"; a rename changes
its ``displayName`` only. Two libraries can each have a column of one name, so a key is
``<connector id>/<drive id>:<column name>`` and applies only to files whose record group at the source is that drive
(``attribute_key_scope.KEYS_SCOPED_BY_GROUP``).

====================================  ===============  ============================================================
Column facet                          Value kind       Why
====================================  ===============  ============================================================
``choice``                            ENUM, one        the choice text is what ``fields`` holds
``choice`` shown as ``checkBoxes``    ENUM, many       a multi-choice column; ``fields`` holds a list of choices
``boolean``                           BOOL
``number``, ``currency``              NUMBER
``dateTime``                          DATE             ``fields`` holds an ISO 8601 time in UTC
``text``, one line                    KEYWORD          one short line, matched as written
``calculated``                        its output type  ``boolean``, ``currency``, ``number``, ``dateTime``, ``text``
``text``, several lines               not an attribute long text belongs to text search
``personOrGroup``, ``lookup``         not an attribute ``fields`` holds the site's own lookup id
                                                       (``<name>LookupId``), not a directory account or a record
                                                       this connector stores
``term``, ``hyperlinkOrPicture``      not an attribute "Sites and list columns response won't contain ... hyperlinkOrPicture,
                                                       term ...": the columns answer carries no facet to type them by
``geolocation``, ``thumbnail``,       not an attribute no filter kind fits
``contentApprovalStatus``, none
====================================  ===============  ============================================================

Left out as well: a hidden or read-only column (SharePoint's own, such as Created, Modified, Author and Editor, which
are already the record's dates and person roles), a name SharePoint reserves (a leading ``_``), and the title, name and
content type every library has.

Who sees a value: SharePoint shows a column in the views and forms a library's owner picks, and no API answer says whom
a view leaves it out for. Every column is RESTRICTED until a field grant for its audience exists: its values are kept
but never indexed or shown.

A value read as unknown, never as empty: a file whose delta item came without its ``listItem`` fields (an item of a link
saved before the expand was asked for), and a value in a shape the column's kind does not take. A column ``fields`` does
not list is empty: Graph leaves empty columns out of ``fields``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from app.connectors.core.attributes.kit import AttributeKit, field_ref
from app.connectors.core.attributes.source import AttributeSource, FieldSpec, Unreadable
from app.modules.attributes.definition import AttributeType, Cardinality
from app.modules.attributes.keys import (
    PART_SEPARATOR,
    InvalidKey,
    encode_part,
    parse_key,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.attributes.definition import AttributeDefinition

#: Whoever may open the file. A library's owner can leave any column out of the views a reader uses.
FILE_READER: Final = "file_reader"
#: The library a definitions item or a record payload belongs to.
DRIVE_KEY: Final = "drive_id"
#: A record payload's ``listItem`` fields; absent when the delta item came without them.
FIELDS_KEY: Final = "fields"
#: The delta expand that brings each file's column values with the listing.
DELTA_EXPAND: Final = "listItem($expand=fields)"

# Every library has them, and the record holds them already: its name, and no filter asks for the content type.
_BUILT_IN: Final = frozenset({"Title", "FileLeafRef", "ContentType"})
_RESERVED_PREFIX: Final = "_"
_MULTI_CHOICE: Final = "checkBoxes"
_CALCULATED: Final[dict[str, tuple[AttributeType, Cardinality]]] = {
    "boolean": (AttributeType.BOOL, Cardinality.ONE),
    "currency": (AttributeType.NUMBER, Cardinality.ONE),
    "number": (AttributeType.NUMBER, Cardinality.ONE),
    "dateTime": (AttributeType.DATE, Cardinality.ONE),
    "text": (AttributeType.KEYWORD, Cardinality.ONE),
}


def _get(obj: Any, name: str, camel: str | None = None) -> Any:  # noqa: ANN401
    """A property of a Graph SDK model or of its JSON, whichever the caller has."""
    if isinstance(obj, dict):
        return obj.get(camel or name)
    return getattr(obj, name, None)


def column_items(drive_id: str, columns: Iterable[Any]) -> list[dict[str, Any]]:
    """The definitions items of one library's columns answer, each marked with the library."""
    return [{"column": column, DRIVE_KEY: drive_id} for column in columns]


def _kind(column: Any) -> tuple[AttributeType, Cardinality, tuple[tuple[str, str], ...]] | None:  # noqa: ANN401
    if _get(column, "boolean") is not None:
        return AttributeType.BOOL, Cardinality.ONE, ()
    if (choice := _get(column, "choice")) is not None:
        choices = _get(choice, "choices") or ()
        options = tuple(dict.fromkeys(c.strip() for c in choices if isinstance(c, str) and c.strip()))
        many = _get(choice, "display_as", "displayAs") == _MULTI_CHOICE
        return AttributeType.ENUM, Cardinality.MANY if many else Cardinality.ONE, tuple((o, o) for o in options)
    if _get(column, "number") is not None or _get(column, "currency") is not None:
        return AttributeType.NUMBER, Cardinality.ONE, ()
    if _get(column, "date_time", "dateTime") is not None:
        return AttributeType.DATE, Cardinality.ONE, ()
    if (text := _get(column, "text")) is not None:
        if _get(text, "allow_multiple_lines", "allowMultipleLines"):
            return None
        return AttributeType.KEYWORD, Cardinality.ONE, ()
    if (calculated := _get(column, "calculated")) is not None:
        mapped = _CALCULATED.get(str(_get(calculated, "output_type", "outputType") or ""))
        return (*mapped, ()) if mapped else None
    return None


def library_fields(item: Any) -> dict[str, Any]:  # noqa: ANN401
    """A record payload from a delta item: its library and its ``listItem`` fields, or no fields when the item came
    without them."""
    list_item = _get(item, "list_item", "listItem")
    fields = _get(list_item, "fields") if list_item is not None else None
    if fields is not None and not isinstance(fields, dict):
        fields = getattr(fields, "additional_data", None)
    drive = _get(_get(item, "parent_reference", "parentReference"), "drive_id", "driveId")
    return {DRIVE_KEY: drive or "", FIELDS_KEY: dict(fields) if isinstance(fields, dict) else None}


class LibraryColumnSource(AttributeSource):
    log_name = "sharepoint"
    record_audiences = frozenset({FILE_READER})
    field_ids_per_kind = True

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        column, drive_id = raw.get("column"), str(raw.get(DRIVE_KEY) or "")
        name = str(_get(column, "name") or "")
        if (
            not drive_id or not name or name in _BUILT_IN or name.startswith(_RESERVED_PREFIX)
            or _get(column, "hidden") or _get(column, "read_only", "readOnly")
        ):
            return None
        kind = _kind(column)
        if kind is None:
            return None
        attr_type, cardinality, options = kind
        label = " ".join(str(_get(column, "display_name", "displayName") or name).split())
        return FieldSpec(
            field_id=name, label=label, type=attr_type, cardinality=cardinality,
            aliases=(name,) if name != label else (),
            # A library's owner picks the views that show a column; no answer says whom they leave it out for.
            audiences=None,
            enum_values=options, kind=drive_id,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        # The Graph client reads any text that looks like a time as a datetime, and like a UUID as a UUID, whatever the
        # column's kind.
        if isinstance(raw, datetime):
            value = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        if isinstance(raw, (date, UUID)):
            return raw.isoformat() if isinstance(raw, date) else str(raw)
        if isinstance(raw, (bool, int, float, str)):
            return raw
        return Unreadable.READ_FAILED

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        drive_id, fields = str(record.get(DRIVE_KEY) or ""), record.get(FIELDS_KEY)
        if not drive_id or not isinstance(fields, dict):
            return {}
        out: dict[str, Any] = {}
        for name, value in fields.items():
            try:
                out[field_ref(drive_id, str(name))] = value
            except InvalidKey:
                continue
        return out

    def unlisted_field(self, record: Mapping[str, Any], field_ref: str) -> Unreadable | None:
        """A column of the file's own library is empty when the fields were read and leave it out, and unread when the
        item came without its fields; another library's column is simply not this file's."""
        drive_id = str(record.get(DRIVE_KEY) or "")
        if not drive_id or isinstance(record.get(FIELDS_KEY), dict):
            return None
        try:
            mine = field_ref.partition(PART_SEPARATOR)[0] == encode_part(drive_id)
        except InvalidKey:
            return None
        return Unreadable.READ_FAILED if mine else None


SOURCE = LibraryColumnSource()


def key_library(definition: AttributeDefinition) -> str:
    """The drive id a column key names."""
    return parse_key(definition.key).parts[0]


@dataclass
class ColumnPass:
    """One sync's reads of its libraries' columns.

    ``items``: the definitions items of every library whose columns were read. ``unread``: places whose columns could
    not be read (a library, or a site whose libraries were not listed): the run then saves no definitions, since a
    partial list would drop the other libraries' columns from the catalog. ``fetched``: the stored catalog's chunk 1 as
    the run began, by field ref, which the file records' values are read against; ``values_read`` is false when this
    build writes no values or the catalog could not be read, and the records then keep what they hold. ``listed``: the
    libraries whose delta came to its end with nothing left unread; ``whole``: those of them listed in full."""

    items: list[dict[str, Any]] = field(default_factory=list)
    unread: int = 0
    fetched: Mapping[str, AttributeDefinition] = field(default_factory=dict)
    values_read: bool = False
    listed: set[str] = field(default_factory=set)
    whole: set[str] = field(default_factory=set)
    synced: set[str] = field(default_factory=set)


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)
