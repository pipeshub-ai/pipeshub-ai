"""What is left of a custom source once its graph delete has committed: its uploaded files, its rows in the four
ingest collections, the attributes it declared, and its push clients and service account.

The delete records an intent before the graph rows go (``record_source_removal``). ``SourceRemovalTask`` works
through it in small steps and clears it only when nothing is left, so a large source is finished over several runs and
a failure is tried again with growing pauses. While the source is still there nothing is touched: a delete that
failed and was put back leaves a source that works.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import TYPE_CHECKING, Any

import httpx

from app.api.middlewares.caller_role import nodejs_endpoint
from app.config.configuration_service import delete_config_confirmed
from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import TokenScopes, config_node_constants
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.services.connector_intents import (
    ConnectorIntentStore,
    names_another_org,
    owner_of,
)
from app.connectors.services.storage_release import (
    ASKED,
    DELETE_BEGUN,
    read_pending_storage_release,
)
from app.connectors.sources.custom_source import watch
from app.connectors.sources.custom_source.model import is_custom_source
from app.connectors.sources.custom_source.upload_storage import StorageElsewhere
from app.core.org_context import for_org
from app.modules.attributes.catalog_store import V2_ROOT
from app.modules.record_index.stores import CATALOG_ROOT as V1_CATALOG_ROOT
from app.services.graph_db.ingest_rows import ingest_rows_for
from app.services.janitor.task import BatchResult
from app.utils.jwt import mint_service_token
from app.utils.request_context import inject_request_headers
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.ingest_rows import IngestRows, UploadRow
    from app.services.janitor.task import JanitorContext

logger = logging.getLogger(__name__)

PENDING_DIRECTORY = "/services/connectors/pendingSourceRemoval/"
ACCESS_PATH = "/api/v1/connectors/internal/custom-sources/{}/remove-access"
ROWS_PAGE = 1_000
UPLOADS_PAGE = 200
#: One batch's time; what is not finished by then is finished by the next.
BATCH_SECONDS = 60.0
RETRY_BASE_MS = 60_000
RETRY_CAP_MS = 6 * 60 * 60 * 1000
#: After a link's end, how long a send that was under way may still arrive.
LINK_GRACE_MS = 5 * 60 * 1000
_FILES_AT_ONCE = 8
#: Tries after which a file on a storage that is no longer the one in use is left there, and said to be.
ELSEWHERE_TRIES = 5
_DELETING = "DELETING"
_TIMEOUT_SECONDS = 30.0


class SourceRemovalError(Exception):
    """Something of a removed source could not be removed yet."""


_INTENTS = ConnectorIntentStore(PENDING_DIRECTORY, SourceRemovalError, "custom source removal")


async def record_source_removal(
    config_service: ConfigurationService, *, org_id: str, connector_id: str, connector: Mapping | None,
) -> None:
    """Before the graph rows go; raises, which aborts the delete, when it cannot be recorded. ``connector`` is the app
    document; any other type owes nothing."""
    if connector is not None and is_custom_source(connector):
        await _INTENTS.record(config_service, org_id=org_id, connector_id=connector_id)


class SourceRemoval:
    """The removal of one source's leftovers. Every step can be repeated."""

    def __init__(
        self,
        graph_provider: Any,  # noqa: ANN401
        delete_files: Callable[[UploadRow], Awaitable[None]],
        remove_access: Callable[[str, str], Awaitable[None]],
        forget_schema: Callable[[str, str], Awaitable[None]],
        *,
        rows: IngestRows | None = None,
        now_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
    ) -> None:
        self.graph = graph_provider
        self.rows = rows or ingest_rows_for(graph_provider)
        self.delete_files = delete_files
        self.remove_access = remove_access
        self.forget_schema = forget_schema
        self.now_ms = now_ms
        self._store = GraphDataStore(logger, graph_provider)

    async def settle(self, org_id: str, connector_id: str, until: float, *, last_try: bool = False) -> str:
        """``done``; ``unfinished`` (more for the next batch); ``waiting`` (a link to a file can still write);
        ``deleting`` (the graph delete has not committed); or ``kept`` (the delete was put back)."""
        with for_org(org_id, job="custom_source.removal"):
            # A failed read raises: it must never pass for a source that is gone.
            app = await self.graph.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
            if app is not None and not names_another_org(app, org_id):
                return "deleting" if app.get("status") == _DELETING else "kept"
            try:
                left = await self.remove_data(org_id, connector_id, until, last_try=last_try)
            finally:
                # Also when a file could not go: the source is gone, so nothing of it may sign in.
                await self.remove_access(org_id, connector_id)
        return left or "done"

    async def remove_data(self, org_id: str, connector_id: str, until: float, *, last_try: bool = False) -> str | None:
        """The files, then the rows, then the attributes of a source that is gone; None when nothing is left. Run inside the org.
        On the ``last_try`` a file that is on another storage than the one in use stays there, and is logged."""
        clock = asyncio.get_running_loop().time
        waiting = False
        after: str | None = None
        while True:
            if clock() >= until:
                return "unfinished"
            async with self._store.transaction(explicit=True) as tx:
                uploads = await self.rows.source_uploads(tx.txn, org_id, connector_id, after, UPLOADS_PAGE)
            if not uploads:
                break
            after = uploads[-1].upload_id
            done = await self._delete_files(uploads, connector_id, last_try=last_try)
            open_link = self.now_ms() - LINK_GRACE_MS
            gone = [u for u in done if (u.link_until or 0) <= open_link]
            waiting = waiting or len(gone) < len(done)
            if gone:
                async with self._store.transaction(explicit=True) as tx:
                    for u in gone:
                        # Only a ``removing`` row can be deleted.
                        await self.rows.move_upload(tx.txn, org_id, connector_id, u.upload_id, u.state, "removing")
                    await self.rows.delete_uploads(tx.txn, org_id, connector_id, [u.upload_id for u in gone])
            if len(done) < len(uploads):
                raise SourceRemovalError(f"{len(uploads) - len(done)} file(s) of a removed source could not be deleted")
        if waiting:
            return "waiting"
        while await self.rows.delete_source_page(org_id, connector_id, ROWS_PAGE):
            if clock() >= until:
                return "unfinished"
        await self.forget_schema(org_id, connector_id)
        return None

    async def _delete_files(self, uploads: list[UploadRow], connector_id: str, *, last_try: bool) -> list[UploadRow]:
        """Those whose files are gone, or are given up."""
        left: list[str] = []
        places = asyncio.Semaphore(_FILES_AT_ONCE)

        async def one(row: UploadRow) -> UploadRow | None:
            async with places:
                try:
                    await self.delete_files(row)
                except StorageElsewhere:
                    if not last_try:
                        logger.warning("A file of a removed source is on a storage that is not in use; it is tried again")
                        return None
                    left.append(row.upload_id)
                except Exception:
                    logger.warning("A file of a removed source is left for later", exc_info=True)
                    return None
            return row

        done = [row for row in await asyncio.gather(*map(one, uploads)) if row is not None]
        if left:
            watch.log_files_left(connector_id, len(left), left)
        return done


async def forget_schema(config_service: ConfigurationService, org_id: str, connector_id: str) -> None:
    """Nothing of a removed source's attribute names and options stays; raises while part of it does."""
    # Imported here: only a removal needs the attribute catalog.
    from app.connectors.sources.custom_source.attributes import Schemas

    if not await Schemas(config_service).forget(org_id, connector_id):
        raise SourceRemovalError("the schema of a removed source was not removed")
    # ``forget`` empties the catalog, which keeps what it replaced for a reader of a live source. The pointer goes
    # before its pages: a pointer to missing pages fails the read of the whole organization's catalog.
    for root in (V1_CATALOG_ROOT, V2_ROOT):
        keys = await config_service.list_keys_in_directory(f"{root}/{org_id}/{connector_id}/")
        for key in sorted(keys, key=lambda k: not k.endswith("/pointer")):
            if not await delete_config_confirmed(config_service, key):
                raise SourceRemovalError("the attribute catalog of a removed source was not removed")


def source_removal(graph_provider: Any, config_service: ConfigurationService) -> SourceRemoval:  # noqa: ANN401
    """The removal with the storage service and the Node backend behind it."""
    content: Any = None

    async def delete_files(row: UploadRow) -> None:
        # Imported here: the upload store is only needed by a source that has files.
        from app.connectors.sources.custom_source import content as uploads
        from app.connectors.sources.custom_source.upload_storage import UploadStorage

        nonlocal content
        if row.upload_id.startswith(uploads._DOCUMENT_ROW):
            return  # an index from a document to its upload: no file of its own
        if content is None:
            content = uploads.Content(
                GraphDataStore(logger, graph_provider), ingest_rows_for(graph_provider),
                UploadStorage(config_service, logger), config_service,
            )
        await content.delete_files(row)

    async def remove_access(org_id: str, connector_id: str) -> None:
        keys = await config_service.get_config(config_node_constants.SECRET_KEYS.value, use_cache=True)
        secret = keys.get("scopedJwtSecret") if isinstance(keys, dict) else None
        if not isinstance(secret, str) or not secret:
            raise SourceRemovalError("service secret unavailable")
        token = mint_service_token(secret, {"orgId": org_id, "scopes": [TokenScopes.CUSTOM_SOURCE_REMOVE.value]})
        url = f"{await nodejs_endpoint(config_service)}{ACCESS_PATH.format(connector_id)}"
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                response = await client.post(url, headers=inject_request_headers({"Authorization": f"Bearer {token}"}))
        except httpx.HTTPError as error:
            raise SourceRemovalError(type(error).__name__) from error
        if response.status_code != 204:
            raise SourceRemovalError(f"the push access of a removed source was not removed: {response.status_code}")

    return SourceRemoval(graph_provider, delete_files, remove_access, partial(forget_schema, config_service))


async def remove_org_sources(
    build: Callable[[], SourceRemoval], config_service: ConfigurationService, org_id: str, connector_ids: Iterable[str],
) -> bool:
    """For the erase of an org: the files and rows of its custom sources, those still in the graph
    (``connector_ids``) and those a delete still owes. False while something is left. Run before the graph erase,
    which would take the rows and leave the files with nothing to name them."""
    pending = [i for i in await _INTENTS.list(config_service) if owner_of(i) == org_id]
    ids = sorted({*connector_ids, *(str(i["connectorId"]) for i in pending)})
    if not ids:
        return True
    removal = build()
    until = asyncio.get_running_loop().time() + BATCH_SECONDS
    for connector_id in ids:
        with for_org(org_id, job="custom_source.removal"):
            if await removal.remove_data(org_id, connector_id, until) is not None:
                return False
            try:
                await removal.remove_access(org_id, connector_id)
            except Exception:
                # Node erases the org's clients and accounts itself; an org it no longer knows must not hold this up.
                logger.warning("The push access of a source of an erased org was not removed", exc_info=True)
    for intent in pending:
        if not await _INTENTS.clear(config_service, intent):
            return False
    return True


async def _delete_goes_on(config_service: ConfigurationService, org_id: str, connector_id: str) -> bool:
    """Whether a confirmed delete is still under way, whatever the source's status says: a sync that was starting can write
    its own over the mark, and the delete goes on. Raises when the store cannot answer."""
    release = await read_pending_storage_release(config_service, org_id, connector_id)
    return release is not None and release.get("state") in (ASKED, DELETE_BEGUN)


class SourceRemovalTask:
    name = "customSourceRemoval"
    interval_seconds = 60.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ()

    def __init__(self, removal: SourceRemoval | None = None) -> None:
        self._removal = removal

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        config_service = ctx.raw_config_service
        now = ctx.now_ms
        pending = [i for i in await _INTENTS.list(config_service) if int(i.get("nextAttemptAt") or 0) <= now]
        counts = BatchResult(processed=len(pending))
        if ctx.dry_run or not pending:
            return counts
        removal = self._removal or source_removal(ctx.graph_provider, config_service)
        until = asyncio.get_running_loop().time() + BATCH_SECONDS
        for intent in pending:
            if asyncio.get_running_loop().time() >= until:
                counts.more = True
                break
            org_id, connector_id = str(owner_of(intent)), str(intent["connectorId"])
            try:
                tries = int(intent.get("attempts") or 0)
                # Read before the source: a delete that ends between the two must not pass for one that was put back.
                goes_on = await _delete_goes_on(config_service, org_id, connector_id)
                outcome = await removal.settle(org_id, connector_id, until, last_try=tries >= ELSEWHERE_TRIES - 1)
                if outcome == "kept" and goes_on:
                    outcome = "deleting"
            except Exception:
                counts.failed += 1
                ctx.logger.warning(
                    "%s: not finished, will try again | org=%s connector=%s attempts=%d",
                    self.name, org_id, connector_id, int(intent.get("attempts") or 0) + 1, exc_info=True,
                )
                await self._put_off(config_service, intent, now)
                continue
            if outcome == "unfinished":
                counts.more = True
            elif outcome in ("done", "kept"):
                if await _INTENTS.clear(config_service, intent) and outcome == "done":
                    counts.deleted += 1
                    ctx.logger.info("%s: the removal is finished | org=%s connector=%s", self.name, org_id, connector_id)
            else:
                counts.skipped += 1
                await self._put_off(config_service, intent, now)
        return counts

    @staticmethod
    async def _put_off(config_service: ConfigurationService, intent: dict[str, Any], now: int) -> None:
        wait = min(RETRY_BASE_MS * 2 ** min(int(intent.get("attempts") or 0), 16), RETRY_CAP_MS)
        await _INTENTS.reschedule(config_service, intent, next_attempt_at=now + wait)


__all__ = [
    "PENDING_DIRECTORY",
    "SourceRemoval",
    "SourceRemovalError",
    "SourceRemovalTask",
    "record_source_removal",
    "remove_org_sources",
    "source_removal",
]
