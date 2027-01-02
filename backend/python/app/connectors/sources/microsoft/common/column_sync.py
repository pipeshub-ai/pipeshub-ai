"""One sync's library columns: read once per library, saved as catalog attributes at the end, and each file's values.

The connector calls it at four points: when the run starts (``start``), once per library it syncs (``read_library``),
for each file record it builds (``values``), and when the run ends (``finish``). Nothing here fails a sync: a read or a
save that fails leaves the catalog as stored and the keys ``building``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsUnreadable,
    read_definitions,
)
from app.connectors.sources.microsoft.common import column_attributes
from app.connectors.sources.microsoft.common.column_attributes import (
    ColumnPass,
    key_library,
    library_fields,
)
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.config.configuration_service import ConfigurationService

#: Pages of one library's columns answer read at most; a library with more is read as unread, never cut.
MAX_COLUMN_PAGES: Final = 20


class LibraryColumnSync:
    def __init__(self, config: ConfigurationService, org_id: str, connector_id: str, connector_name: str,
                 logger: logging.Logger) -> None:
        self._config, self._org_id, self._connector_id = config, org_id, connector_id
        self._connector_name, self._logger = connector_name, logger
        self.state = ColumnPass()

    def kit(self) -> AttributeKit:
        return column_attributes.attribute_kit_for(self._connector_id, self._connector_name)

    def writes_values(self) -> bool:
        return entities.writes_values(self._connector_name)

    async def start(self) -> None:
        """A new run: the stored catalog's chunk 1 is what this run's file values are read against. The catalog is
        saved only at the end, once every library's columns were read, so a library added this run gets values from
        the next one."""
        self.state = ColumnPass()
        if not self.writes_values():
            return
        try:
            stored = await GenerationalCatalogStore(self._config).load_scope(self._org_id, self._connector_id)
        except Exception as e:
            error_class.log_failure(self._logger, "sharepoint.columns.stored_unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self._connector_id)
            return
        self.state.fetched = self.kit().fetched(stored)
        self.state.values_read = True

    def delta_query(self) -> str:
        """The query the delta listing of a library adds, so each file's column values come with it."""
        return f"?$expand={column_attributes.DELTA_EXPAND}" if self.state.values_read else ""

    async def read_library(self, drive_id: str, read_page: Callable[[str | None], Awaitable[Any]]) -> None:
        """One library's columns. ``read_page(next_link)`` answers one page of ``/drives/{id}/list/columns`` (the first
        for None). A page that fails, or more pages than ``MAX_COLUMN_PAGES``, leaves the library unread."""
        self.state.synced.add(drive_id)
        columns: list[Any] = []
        next_link: str | None = None
        try:
            for _ in range(MAX_COLUMN_PAGES):
                page = await read_page(next_link)
                value = getattr(page, "value", None)
                if not isinstance(value, list):
                    raise DefinitionsUnreadable("the columns answer holds no list")
                columns.extend(value)
                next_link = getattr(page, "odata_next_link", None)
                if not isinstance(next_link, str) or not next_link:
                    break
            else:
                raise DefinitionsUnreadable("more column pages than read")
        except Exception as e:
            self.unread()
            error_class.log_failure(self._logger, "sharepoint.columns.library_unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self._connector_id, drive_id=drive_id)
            return
        self.state.items.extend(column_attributes.column_items(drive_id, columns))

    def unread(self) -> None:
        """A place whose libraries' columns this run cannot read: a library, or a site whose libraries were not listed."""
        self.state.unread += 1

    def listed(self, drive_id: str, *, whole: bool) -> None:
        """The delta of ``drive_id`` came to its end with nothing left unread; ``whole`` when it listed every item."""
        self.state.listed.add(drive_id)
        if whole:
            self.state.whole.add(drive_id)

    def values(self, item: Any, drive_id: str) -> dict[str, Any] | None:  # noqa: ANN401
        """A file's column values by catalog key, from the delta item. None, which keeps what the record holds, when
        this run reads no values. An item without its fields stores every column of its library as unread."""
        if not self.state.values_read:
            return None
        payload = {**library_fields(item), column_attributes.DRIVE_KEY: drive_id}
        return self.kit().values(payload, self.state.fetched)

    async def finish(self, *, complete: bool) -> None:
        """Save the columns of every library as the catalog, when all were read, and record coverage. ``complete``: the
        run read every part of the source. A key is ``indexed`` only once a run listed every library it syncs in full;
        a later run keeps that for the keys of the libraries it listed to the end, and the rest go back to ``building``.
        Never raises."""
        try:
            await self._finish(complete=complete)
        except Exception as e:
            error_class.log_failure(self._logger, "sharepoint.columns.finish_failed", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self._connector_id)

    async def _finish(self, *, complete: bool) -> None:
        state, kit = self.state, self.kit()
        found = None
        if state.unread:
            log_event(self._logger, "sharepoint.columns.not_registered", level=logging.WARNING,
                      connector_id=self._connector_id, unread=state.unread)
        else:
            try:
                found = await kit.register(self._config, self._org_id, read_definitions([state.items]))
            except Exception as e:
                error_class.log_failure(self._logger, "sharepoint.columns.not_registered", e, level=logging.WARNING,
                                        include_error_text=False, connector_id=self._connector_id)
            else:
                log_event(self._logger, "sharepoint.columns.registered", connector_id=self._connector_id,
                          libraries=len(state.synced), definitions=len(found.definitions), left_out=found.left_out,
                          restricted=found.restricted, refused=found.refused)
        if not self.writes_values():
            return
        if found is None or not state.values_read:
            stored = await GenerationalCatalogStore(self._config).load_scope(self._org_id, self._connector_id)
            await kit.record_coverage(self._config, self._org_id, stored, (), complete=False, log=self._logger)
            return
        read = [d for d in state.fetched.values() if key_library(d) in state.listed]
        whole = complete and bool(state.synced) and state.synced <= state.whole
        await kit.record_coverage(self._config, self._org_id, found.definitions, read, complete=whole,
                                  log=self._logger)
