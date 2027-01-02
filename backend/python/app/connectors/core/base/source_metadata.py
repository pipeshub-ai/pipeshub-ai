"""Source metadata an edition reads onto the records a connector writes, kept in ``Record.edition_fields``.

Reading it is an extension point, ``SourceMetadataReader``, read through ``harness_edition().port``. The connectors
call it at the points where a source can say more about an item (a Drive file's metadata, a OneDrive or SharePoint
item, a Box entry, a Confluence page, an Outlook mail); what is read and under which keys is the edition's. This
build's default reads nothing: a record keeps the fields it holds, and a new record has none. A read never fails a
sync: a source that cannot say leaves the record as it was.
"""

from __future__ import annotations

import copy
import logging
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Final, Protocol

from app.core.org_context import org_of
from app.models.entities import EDITION_FIELDS_KEY, EditionFields, clean_edition_fields
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
    from logging import Logger

    from app.models.entities import Record

logger = logging.getLogger(__name__)


class DriveMetadata(Protocol):
    """One Drive sync's reads: the fields a file's metadata gives."""

    def fields_for(self, metadata: Mapping[str, Any], held: EditionFields) -> EditionFields: ...


class ItemMetadata(Protocol):
    """One OneDrive or SharePoint sync's reads of its files' fields."""

    def new_sync(self) -> None: ...

    async def fields_for(
        self, drive_id: str, item_id: str, held: EditionFields, *, changed: bool, version: str | None = None,
        revision: str | None = None,
    ) -> EditionFields:
        """``version``: the label of the version people who can read the item see, when it is not the current one.
        ``revision``: the item's eTag, given while the item's library is listed in full: the fields may then be read for
        many items at once, and are used only when they are this version's."""
        ...

    def skip(self, drive_id: str, item_id: str) -> None:
        """The caller listed this item and does not sync it: its fields will not be asked for."""
        ...


class ContentMetadata(Protocol):
    """One Confluence sync's reads of its pages' and blog posts' fields."""

    def new_sync(self) -> None: ...

    async def fields_for(
        self, datasource: Any, content_type: str, item_id: str, space_id: str | None, held: EditionFields  # noqa: ANN401
    ) -> EditionFields: ...


class SourceMetadataReader(ABC):
    """What a connector reads of an item beyond its own model. Each answer is the item's complete edition fields
    given those the record holds (``held``); a key whose value is ``None`` is one the item no longer has."""

    @abstractmethod
    async def drive_metadata(
        self, build_service: Callable[[Sequence[str]], Awaitable[Any]], logger: Logger
    ) -> DriveMetadata:
        """A Drive sync's reads, prepared once per sync through a service ``build_service`` makes with the scopes
        it is given. Never raises: a read that fails keeps every record's fields."""

    @abstractmethod
    def drive_source(self, source: Any, metadata: Callable[[], DriveMetadata]) -> Any:  # noqa: ANN401
        """``source`` (a Drive data source), asking Drive for what the sync's reads need where it needs it."""

    @abstractmethod
    def item_metadata(self, client: Callable[[], Any], logger: Logger) -> ItemMetadata:
        """A OneDrive or SharePoint sync's reads, through the connector's current Graph client (``client``)."""

    def box_fields(self) -> tuple[str, ...]:
        """The fields a Box listing and file read add for ``box_metadata``; none here."""
        return ()

    def box_metadata(self, entry: Mapping[str, object], held: EditionFields) -> EditionFields:
        """A Box file's fields, from an entry read with ``box_fields``; here the ones the record holds."""
        return held

    def confluence_metadata(self, logger: Logger) -> ContentMetadata:
        """A Confluence sync's reads; here none."""
        return _HeldContentMetadata()

    def mail_expand(self) -> tuple[str, ...]:
        """What an Outlook folder's delta read expands for ``mail_metadata``; none here, so nothing is read."""
        return ()

    def mail_metadata(self, message: object, held: EditionFields) -> EditionFields:
        """A mail's fields, from a message read with ``mail_expand``; here the ones the record holds."""
        return held

    async def ready(self, org_id: str | None) -> None:
        """Called by an async read path (``prepare_shown_fields``) before it shows records of ``org_id``
        (``shown_fields``, ``context_lines``), so a reader whose answer depends on the org's settings has read them;
        nothing here. A read may call it more than once, so a reader keeps what it read. If it raises, the fields are withheld."""
        return

    def shown_fields(self, fields: EditionFields, org_id: str | None) -> EditionFields:
        """The held ``fields`` of a record of ``org_id`` (the record's own org) that a reader is shown, wherever the record
        or a header built from it is returned (``api_record``, ``Record.to_llm_context``, the search API); all of them here.
        ``fields`` is the caller's own copy, which a reader may change: a caller tells what was withheld by comparing the
        answer with the fields it holds. An async caller awaits ``ready`` for ``org_id`` first."""
        return fields

    def context_lines(self, fields: EditionFields) -> list[str]:
        """The lines that tell a model reading a record what its held ``fields`` say (``Record.to_llm_context``, after
        the record's own header lines), one fact a line; none here. The values are the source's own words: a line break in a line is escaped where
        the lines are shown, and a reader limits their length. A line that starts ``* `` is read as a field of the record, as a
        typed record's own are, by the tools that list and cite records."""
        return []


class _HeldDriveMetadata:
    def fields_for(self, metadata: Mapping[str, Any], held: EditionFields) -> EditionFields:
        return held


class _HeldItemMetadata:
    def new_sync(self) -> None:
        return None

    async def fields_for(
        self, drive_id: str, item_id: str, held: EditionFields, *, changed: bool, version: str | None = None,
        revision: str | None = None,
    ) -> EditionFields:
        return held

    def skip(self, drive_id: str, item_id: str) -> None:
        return None


class _HeldContentMetadata:
    def new_sync(self) -> None:
        return None

    async def fields_for(
        self, datasource: Any, content_type: str, item_id: str, space_id: str | None, held: EditionFields  # noqa: ANN401
    ) -> EditionFields:
        return held


HELD_DRIVE_METADATA: Final = _HeldDriveMetadata()


class KeepHeldMetadata(SourceMetadataReader):
    """Reads nothing: every record keeps the fields it holds, and nothing is asked of the source."""

    async def drive_metadata(
        self, build_service: Callable[[Sequence[str]], Awaitable[Any]], logger: Logger
    ) -> DriveMetadata:
        return HELD_DRIVE_METADATA

    def drive_source(self, source: Any, metadata: Callable[[], DriveMetadata]) -> Any:  # noqa: ANN401
        return source

    def item_metadata(self, client: Callable[[], Any], logger: Logger) -> ItemMetadata:
        return _HeldItemMetadata()


KEEP_HELD_METADATA: Final = KeepHeldMetadata()


def source_metadata() -> SourceMetadataReader:
    """This process's source metadata reader."""
    from app.edition_services import harness_edition

    return harness_edition().port(SourceMetadataReader, KEEP_HELD_METADATA)


def shown_edition_fields(fields: Mapping[str, Any], org_id: str | None) -> EditionFields:
    """What a reader of a record of ``org_id`` is shown of its ``fields``. The reader is given a copy, nested
    values included: it may change what it is given, and the caller compares its answer with what the record holds."""
    return source_metadata().shown_fields(copy.deepcopy(dict(fields)), org_id)


async def prepare_shown_fields(records: Iterable[object]) -> None:
    """Awaited by an async read path before it shows ``records`` (stored documents or ``Record`` models): readies the
    reader for the org of each one that holds source metadata.

    Which fields may be shown is unknown when the reader cannot be readied, so those records lose the fields here
    and the read goes on: optional metadata never fails a search, a record page or an answered write."""
    by_org: dict[str | None, list[object]] = {}
    for record in records:
        if isinstance(record, dict):
            if record.get(EDITION_FIELDS_KEY):
                by_org.setdefault(org_of(record), []).append(record)
        elif getattr(record, "edition_fields", None):
            by_org.setdefault(getattr(record, "org_id", None), []).append(record)
    for org_id, held in by_org.items():
        try:
            await source_metadata().ready(org_id)
        except Exception as exc:
            log_failure(
                logger, "source_metadata.withheld", exc, level=logging.WARNING, include_error_text=False,
                org_id=org_id, records=len(held),
            )
            for record in held:
                if isinstance(record, dict):
                    record.pop(EDITION_FIELDS_KEY, None)
                else:
                    record.edition_fields = None


async def keep_shown_fields(copies: Iterable[dict[str, Any]]) -> None:
    """Leaves ``copies`` of stored documents, which a run's journal keeps, only the source metadata a reader is shown."""
    held = [copy_ for copy_ in copies if copy_.get(EDITION_FIELDS_KEY)]
    await prepare_shown_fields(held)
    for copy_ in held:
        if EDITION_FIELDS_KEY in copy_:  # gone where the reader could not be readied
            copy_[EDITION_FIELDS_KEY] = shown_edition_fields(clean_edition_fields(copy_[EDITION_FIELDS_KEY]), org_of(copy_))


def held_metadata(existing: Record | None) -> EditionFields:
    """The edition fields the stored record holds (none for a new record)."""
    return clean_edition_fields(getattr(existing, "edition_fields", None))


def metadata_changed(existing: Record | None, fields: Mapping[str, Any]) -> bool:
    """Whether ``fields`` differ from what the stored record holds: a change the record is written again for."""
    return existing is not None and held_metadata(existing) != clean_edition_fields(fields)


def apply_source_metadata(record: Record, existing: Record | None, fields: Mapping[str, Any]) -> bool:
    """Sets ``fields`` on ``record`` and, for a key the stored record holds that the source no longer gives, a
    ``None`` that clears it (the upserts merge, so an omitted key would keep the old value). Answers whether the
    fields changed."""
    record.edition_fields = {
        **dict.fromkeys(held_metadata(existing)),
        **clean_edition_fields(fields),
    } or None
    return metadata_changed(existing, fields)


__all__ = [
    "HELD_DRIVE_METADATA",
    "KEEP_HELD_METADATA",
    "ContentMetadata",
    "DriveMetadata",
    "ItemMetadata",
    "KeepHeldMetadata",
    "SourceMetadataReader",
    "apply_source_metadata",
    "held_metadata",
    "keep_shown_fields",
    "metadata_changed",
    "prepare_shown_fields",
    "shown_edition_fields",
    "source_metadata",
]
