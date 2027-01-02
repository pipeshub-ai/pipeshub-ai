"""One Drive sync's labels: the definitions pass, ``includeLabels`` on the Drive calls, and each file's values.

Labels are read only when the credential holds a labels scope (``DRIVE_LABELS_SCOPES``). A connection made before the
scope was asked for, or a Workspace whose domain-wide delegation grant lacks it, keeps syncing as before: no definitions
pass, no ``includeLabels``, no value written, and one ``drive_labels.scope_missing`` line per run. Keys stored by an
earlier run are demoted then, so a value no run refreshes reads as unknown, never as a current one.

The definitions come from ``labels.list`` in the full view, with ``publishedOnly`` (current published revisions,
disabled labels included: https://developers.google.com/workspace/drive/labels/reference/rest/v2/labels/list), read as
the connecting user (personal) or the admin (Workspace). Which fields a file's reader may read comes from that reader's
own ``labels.list`` (``appliedCapabilities.canRead``): once per run for the personal connector, once per impersonated
reader per run for Workspace. A reader whose labels cannot be read may read nothing, so every field its listings do not
show is unknown.

``includeLabels`` names at most ``MAX_INCLUDED_LABELS`` labels, in the kit's field order; the fields of labels past it
are not fetched this run (``fetch_within``), so they read as unknown, and the run logs how many were left out.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from app.connectors.core.attributes.kit import DefinitionsUnreadable, read_definitions
from app.connectors.sources.google.common import drive_label_attributes as labels_attrs
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from app.connectors.core.attributes.kit import AttributeKit, DefinitionsPass
    from app.modules.attributes.definition import AttributeDefinition

#: The scope this connector asks for to read labels (https://developers.google.com/identity/protocols/oauth2/scopes,
#: "See your Google Drive labels").
DRIVE_LABELS_SCOPE = "https://www.googleapis.com/auth/drive.labels.readonly"
#: Any scope ``labels.list`` accepts.
DRIVE_LABELS_SCOPES = frozenset({
    DRIVE_LABELS_SCOPE,
    "https://www.googleapis.com/auth/drive.labels",
    "https://www.googleapis.com/auth/drive.admin.labels",
    "https://www.googleapis.com/auth/drive.admin.labels.readonly",
})
#: Label ids one ``includeLabels`` names. Drive states no limit; each id rides on every list, changes and get URL.
MAX_INCLUDED_LABELS = 50
#: ``labels.list`` page size: the documented maximum.
LABELS_PAGE_SIZE = 200
#: Pages one ``labels.list`` read may take before the read counts as unread: a token that never ends is no answer.
MAX_LABEL_PAGES = 100
#: The Drive calls that return a file resource, so take ``includeLabels``.
_FILE_CALLS = frozenset({"files_list", "files_get", "changes_list"})


class LabelsScopeMissing(Exception):
    """The credential may not read labels: the Labels API refused it (403: no labels scope granted, or the API is off) or the delegation grant lacks it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def list_labels(service: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    """Every label ``service`` (a Labels API v2 client) may read, in the full view. Raises ``LabelsScopeMissing`` when
    the credential holds no labels scope, ``DefinitionsUnreadable`` for an answer that is not a list of labels."""
    pages: list[object] = []
    token: str | None = None
    for _ in range(MAX_LABEL_PAGES):
        request = service.labels().list(view="LABEL_VIEW_FULL", publishedOnly=True, pageSize=LABELS_PAGE_SIZE,
                                        **({"pageToken": token} if token else {}))
        try:
            body = await asyncio.to_thread(request.execute)
        except HttpError as e:
            # A 403 is a refusal, not a transient failure: the Labels API answers exceeded quota with 429
            # (https://developers.google.com/workspace/drive/labels/limits, read 2027-01-02). The error reasons that
            # would tell an ungranted scope from a disabled API are not in the API's reference, so none is read.
            if getattr(e.resp, "status", None) == 403:
                raise LabelsScopeMissing("forbidden") from e
            raise
        except RefreshError as e:
            # A delegated token asking for a scope the admin's grant lacks is refused at the token request
            # (access_denied, https://developers.google.com/identity/protocols/oauth2/service-account, read 2027-01-02).
            raise LabelsScopeMissing("not_delegated") from e
        if not isinstance(body, dict):
            raise DefinitionsUnreadable("labels.list answered no object")
        pages.append(body.get("labels", []))
        token = body.get("nextPageToken")
        if not token:
            return list(read_definitions(pages))
    raise DefinitionsUnreadable("labels.list did not end")


def merge_include_labels(held: object, ours: Sequence[str]) -> str | None:
    """``includeLabels`` naming the ids already asked for (``held``, comma separated) and ``ours``, each once."""
    out: dict[str, None] = {}
    for part in (str(held).split(",") if held else ()):
        if part.strip():
            out[part.strip()] = None
    for label_id in ours:
        out[label_id] = None
    return ",".join(out) or None


class _IncludeLabels:
    """A Drive data source whose file calls also name the sync's label ids, merged with any the caller named."""

    def __init__(self, source: Any, ids: Callable[[], Sequence[str]]) -> None:  # noqa: ANN401
        self._source = source
        self._ids = ids

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        attr = getattr(self._source, name)
        if name not in _FILE_CALLS:
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            ids = self._ids()
            if ids:
                kwargs["includeLabels"] = merge_include_labels(kwargs.get("includeLabels"), ids)
            return attr(*args, **kwargs)

        return call


def with_label_ids(source: Any, ids: Callable[[], Sequence[str]]) -> Any:  # noqa: ANN401
    """``source``, its file calls naming ``ids()`` in ``includeLabels``. Applied under the edition's own wrapper, so
    an ``includeLabels`` that wrapper adds is merged here, never replaced."""
    return _IncludeLabels(source, ids)


class DriveLabelSync:
    """A connector's labels across one run (``load`` at its start, ``finish`` at its end)."""

    def __init__(
        self, connector: Any,  # noqa: ANN401
        build_service: Callable[[str | None], Awaitable[Any]],
        granted_scopes: Callable[[], Awaitable[frozenset[str] | None]] | None = None,
    ) -> None:
        self.c = connector
        self._build = build_service
        self._granted = granted_scopes
        self.reset()

    def reset(self) -> None:
        self.found: DefinitionsPass | None = None
        self.include: list[str] = []
        self.state = "off"
        self._readable: dict[str | None, frozenset[str]] = {}
        self._readers_missing = 0

    def _writes(self) -> bool:
        return entities.writes_values(self.c.connector_name)

    def kit(self) -> AttributeKit:
        name = self.c.connector_name
        return labels_attrs.attribute_kit_for(self.c.connector_id, getattr(name, "value", str(name)))

    def wrap(self, source: Any) -> Any:  # noqa: ANN401
        """``source`` with its file calls naming this run's label ids; unchanged while records store no values."""
        return with_label_ids(source, lambda: self.include) if self._writes() else source

    def _missing(self, reason: str) -> None:
        self.state = "scope_missing"
        log_event(self.c.logger, "drive_labels.scope_missing", connector_id=self.c.connector_id, reason=reason)

    async def load(self) -> None:
        """The run's definitions pass. Never raises: labels that cannot be read leave the run without them."""
        self.reset()
        if not self._writes():
            return
        try:
            granted = await self._granted() if self._granted is not None else None
        except Exception as e:  # an unread token is checked by the call below
            error_class.log_failure(self.c.logger, "drive_labels.scopes_unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.c.connector_id)
            granted = None
        if granted is not None and not granted & DRIVE_LABELS_SCOPES:
            self._missing("not_granted")
            return
        try:
            labels = await list_labels(await self._build(None))
            found = await self.kit().register(
                self.c.config_service, self.c.data_entities_processor.org_id, labels_attrs.label_definitions(labels),
                fetch_within=self._within_cap,
            )
        except LabelsScopeMissing as e:
            self._missing(e.reason)
            return
        except Exception as e:  # labels never fail the sync
            self.state = "unread"
            error_class.log_failure(self.c.logger, "drive_labels.unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.c.connector_id)
            return
        if found.values_deferred:
            self.state = "unread"
            log_event(self.c.logger, "drive_labels.values_deferred", level=logging.WARNING,
                      connector_id=self.c.connector_id)
            return
        self.found = found
        self.include = labels_attrs.label_ids(found.fetched)
        self._readable[None] = labels_attrs.readable_fields(labels)
        self.state = "read"
        log_event(self.c.logger, "drive_labels.registered", connector_id=self.c.connector_id,
                  definitions=len(found.definitions), fetched=len(found.fetched), labels=len(self.include),
                  restricted=found.restricted)

    def _within_cap(self, fetched: Mapping[str, AttributeDefinition]) -> dict[str, AttributeDefinition]:
        ids = labels_attrs.label_ids(fetched)
        kept = set(ids[:MAX_INCLUDED_LABELS])
        if len(ids) > MAX_INCLUDED_LABELS:
            log_event(self.c.logger, "drive_labels.over_cap", level=logging.WARNING, connector_id=self.c.connector_id,
                      labels=len(ids), cap=MAX_INCLUDED_LABELS)
        return {ref: d for ref, d in fetched.items() if labels_attrs.label_of(ref) in kept}

    async def readable_for(self, reader: str | None) -> frozenset[str]:
        """The fetched fields ``reader`` (an impersonated user; None for the run's own credential) may read, read once
        per run. A reader whose labels cannot be read may read none."""
        if self.found is None:
            return frozenset()
        if reader in self._readable:
            return self._readable[reader]
        try:
            readable = labels_attrs.readable_fields(await list_labels(await self._build(reader)))
        except Exception as e:  # that reader's fields read as unknown
            self._readers_missing += 1
            if not isinstance(e, LabelsScopeMissing):
                error_class.log_failure(self.c.logger, "drive_labels.reader_unread", e, level=logging.WARNING,
                                        include_error_text=False, connector_id=self.c.connector_id)
            readable = frozenset()
        self._readable[reader] = readable
        return readable

    def values(self, metadata: Mapping[str, Any], readable: Iterable[str]) -> dict[str, Any] | None:
        """A file's values by catalog key; None leaves what the record holds (labels not read this run)."""
        if self.found is None or not self._writes():
            return None
        fetched = self.found.fetched
        return self.kit().values(labels_attrs.with_read_fields(metadata, fetched, readable), fetched)

    async def finish(self, *, complete: bool) -> None:
        """Coverage at the end of a run: the fetched keys are ``indexed`` once a complete full run read every file
        with them; a run that read no labels while records store them demotes every stored key. Never raises."""
        if not self._writes():
            return
        if self._readers_missing:
            log_event(self.c.logger, "drive_labels.readers_unread", level=logging.WARNING,
                      connector_id=self.c.connector_id, readers=self._readers_missing)
        org_id = self.c.data_entities_processor.org_id
        kit = self.kit()
        try:
            if self.found is None:
                stored = await GenerationalCatalogStore(self.c.config_service).load_scope(org_id, self.c.connector_id)
                if stored:
                    await kit.record_coverage(self.c.config_service, org_id, stored, (), complete=False,
                                              log=self.c.logger)
                return
            await kit.record_coverage(self.c.config_service, org_id, self.found.definitions,
                                      self.found.fetched.values(), complete=complete,
                                      log=self.c.logger)
        except Exception as e:  # the run's own outcome is the one seen
            error_class.log_failure(self.c.logger, "drive_labels.coverage_failed", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.c.connector_id)


def apply_label_values(record: Any, existing: Any, values: dict[str, Any] | None) -> bool:  # noqa: ANN401
    """Sets a file's label values on ``record``; answers whether they differ from what the stored record holds (a
    stored record with no map yet differs too, so a file without labels is written once and reads as holding none)."""
    if values is None:
        return False
    record.source_attributes = values
    return existing is not None and getattr(existing, "source_attributes", None) != values


__all__ = [
    "DRIVE_LABELS_SCOPE",
    "DRIVE_LABELS_SCOPES",
    "MAX_INCLUDED_LABELS",
    "apply_label_values",
    "DriveLabelSync",
    "LabelsScopeMissing",
    "list_labels",
    "merge_include_labels",
    "with_label_ids",
]
