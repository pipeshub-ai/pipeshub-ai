"""One Box sync's record attributes: the definitions pass, the fields a listing adds, each item's values, coverage.

The pass runs once a run, before the first listing, and only while Box records are written with their values
(``entities.writes_values``): a build that writes none makes no extra call. It reads every page of the enterprise's
metadata templates and saves them, with the item fields, as the connector's catalog scope. Saving is all or nothing: a
page that fails or does not read would drop templates the catalog still holds, so the stored catalog is left as it was
and this run's records keep the values they hold.

Values are written with the record (Box is not a claim writer). An item read by a call that did not ask for the fields
(no ``tags`` in the entry) keeps what its record holds. Keys are ``indexed`` once a full walk listed every item with
them; an incremental run keeps what a walk earned.
"""

from __future__ import annotations

import logging
import weakref
from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import DefinitionsPass, read_definitions
from app.connectors.sources.box import metadata_fields
from app.models import entities
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.connectors.core.attributes.kit import AttributeKit
    from app.modules.attributes.definition import AttributeDefinition


class TemplatesUnread(Exception):
    """A page of the enterprise's metadata templates could not be read."""


class BoxAttributes:
    def __init__(self, connector: Any) -> None:  # noqa: ANN401
        # Weak: the connector holds this, and a connector dropped without cleanup() must be freed at once, threads and all.
        self._connector = weakref.ref(connector)
        self.reset()

    @property
    def c(self) -> Any:  # noqa: ANN401
        return self._connector()

    def reset(self) -> None:
        """A new run: the next listing reads the definitions again."""
        self.attempted = False
        self.found: DefinitionsPass | None = None
        self._places: dict[str, tuple[int, int]] = {}
        # Of the fetched fields, the templates a listing asks for: ``<scope>.<templateKey>`` -> {field key: field id}.
        self.templates: dict[str, dict[str, str]] = {}

    def on(self) -> bool:
        return entities.writes_values(getattr(self.c.connector_name, "value", self.c.connector_name))

    def kit(self) -> AttributeKit:
        name = self.c.connector_name
        return metadata_fields.attribute_kit_for(self.c.connector_id, getattr(name, "value", str(name)), self._places)

    async def load(self) -> None:
        if self.attempted or not self.on():
            return
        self.attempted = True
        self.found, self.templates = None, {}
        try:
            templates = await self._read_templates()
            definitions = [*metadata_fields.item_definitions(), *metadata_fields.template_definitions(templates)]
        except Exception as e:
            # Never fails the sync: without definitions every record keeps what it holds.
            error_class.log_failure(self.c.logger, "box.attributes.templates_unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.c.connector_id)
            return
        self._places = metadata_fields.template_places(definitions)
        by_id = {str(d.get("id") or "").strip(): d for d in definitions if metadata_fields.TEMPLATE_KEY in d}
        try:
            found = await self.kit().register(
                self.c.config_service, self.c.data_entities_processor.org_id, definitions,
                fetch_within=lambda fetched: self.within_listing(fetched, by_id),
            )
        except Exception as e:
            error_class.log_failure(self.c.logger, "box.attributes.register_failed", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.c.connector_id)
            return
        log_event(self.c.logger, "box.attributes.registered", connector_id=self.c.connector_id,
                  definitions=len(found.definitions), left_out=found.left_out, refused=found.refused,
                  restricted=found.restricted, fetched=len(found.fetched), fetched_cut=found.cut)
        if found.values_deferred:
            # A cut key's demotion failed: this run reads no values, and every record keeps what it holds.
            return
        self.found = found
        self.templates = self._listed_templates(found.fetched, by_id)

    @staticmethod
    def within_listing(fetched: Mapping[str, AttributeDefinition],
                       by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, AttributeDefinition]:
        """The fetched fields one listing can carry, in the kit's order: every item field, and the fields of the first
        ``MAX_LISTED_TEMPLATES`` templates. A field left out reads unknown on every record (``building``)."""
        kept: dict[str, AttributeDefinition] = {}
        kinds: list[str] = []
        for field_id, definition in fetched.items():
            raw = by_id.get(field_id)
            if raw is None:
                kept[field_id] = definition
                continue
            kind = metadata_fields.template_kind(raw[metadata_fields.TEMPLATE_KEY])
            if kind not in kinds:
                if len(kinds) >= metadata_fields.MAX_LISTED_TEMPLATES:
                    continue
                kinds.append(kind)
            kept[field_id] = definition
        return kept

    @staticmethod
    def _listed_templates(fetched: Mapping[str, AttributeDefinition],
                          by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for field_id in fetched:
            raw = by_id.get(field_id)
            if raw is not None:
                kind = metadata_fields.template_kind(raw[metadata_fields.TEMPLATE_KEY])
                out.setdefault(kind, {})[str(raw.get("key") or "")] = field_id
        return out

    async def _read_templates(self) -> list[Mapping[str, Any]]:
        """Every enterprise metadata template, page by page for as long as Box gives a next marker. A page that failed
        or is not a list of objects raises: a short list would drop templates the enterprise has."""
        pages: list[object] = []
        marker: str | None = None
        seen: set[str] = set()
        while True:
            res = await self.c.data_source.metadata_templates_get_enterprise_templates(
                marker=marker, limit=metadata_fields.TEMPLATES_PAGE)
            if not res.success:
                raise TemplatesUnread
            page = self.c._to_dict(res.data)
            entries = page.get("entries")
            pages.append([self.c._to_dict(e) if not isinstance(e, dict) else e for e in entries]
                         if isinstance(entries, list) else entries)
            marker = page.get("next_marker") or None
            if not marker or marker in seen:
                break
            seen.add(marker)
        return read_definitions(pages)

    def listing_fields(self) -> tuple[str, ...]:
        """What a listing adds to its ``fields`` for this run's values; none without definitions."""
        if self.found is None:
            return ()
        return (*metadata_fields.ITEM_LISTING_FIELDS, *(f"metadata.{kind}" for kind in self.templates))

    def values(self, entry: Mapping[str, Any]) -> dict[str, Any] | None:
        """An entry's values by catalog key; None leaves what the record holds (no definitions this run, or the entry
        was read without the fields)."""
        if self.found is None:
            return None
        items = metadata_fields.item_values(entry)
        if items is None:
            return None
        fields = {**items, **metadata_fields.template_values(entry, self.templates)}
        return self.kit().values(fields, self.found.fetched)

    async def finish(self, *, complete: bool) -> None:
        """Coverage at the end of a run: the fetched keys are ``indexed`` once a full walk listed every item with them
        (``complete``); the others are ``building``. Never raises, so the run's own outcome is the one seen."""
        if self.found is None:
            return
        try:
            await self.kit().record_coverage(
                self.c.config_service, self.c.data_entities_processor.org_id, self.found.definitions,
                self.found.fetched.values(), complete=complete, log=self.c.logger,
            )
        except Exception as e:
            error_class.log_failure(self.c.logger, "box.attributes.coverage_failed", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.c.connector_id)
