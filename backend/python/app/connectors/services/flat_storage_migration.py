"""One-off move of stored copies still filed under the flat ``records/<vrid>``
layout (records indexed before hierarchical storage) into
``records/<connector>/<groups>/<record path>``.

Pattern match greps ``records/<connector>/`` only, so a flat copy is invisible
to it. Records that are indexed again are relocated by BlobStorage itself; this
covers the ones that never are.

Walks storage's listing of flat documents, not the graph: only flat copies cost
anything. One replica runs it (the Redis leader lock the connector sweeps use).
Progress is kept per org in the KV store, so a restart resumes from the last
page. A pass that hit failures is run again, up to MAX_PASSES; a copy with no
record left to own it stays where it is. A run that moved nothing at all is not
recorded as done: the next start tries it again.
"""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import Routes
from app.connectors.core.base.data_processor.storage_cleanup import (
    StorageCleanupHelper,
    choose_storage_owner,
)
from app.core.org_context import for_org, system
from app.modules.artifacts.reader import record_artifact_reader
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.storage_move import MoveTreeError, post_move_tree
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_processor.storage_cleanup import Handover
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.modules.transformers.blob_storage import BlobStorage

PROGRESS_DIRECTORY = "/services/storageMigration/flatToHierarchical/"
LEADER_KEY = "flat_storage_migration:leader"
MAX_PASSES = 3
_PAGE = 500
_NAMED_FAILURES = 5
_MAX_REASONS = 5
# An error text can name the document it failed on; the rest share one entry.
_MAX_TRACKED_REASONS = 50


def _key(org_id: str) -> str:
    return f"{PROGRESS_DIRECTORY}{org_id}"


class FlatStorageMigration:
    def __init__(
        self,
        logger: logging.Logger,
        config_service: ConfigurationService,
        graph_provider: Any,  # noqa: ANN401 - IGraphDBProvider
        blob_storage: BlobStorage,
        lock: LeaderLock,
    ) -> None:
        self.logger = logger
        self.config_service = config_service
        self.graph_provider = graph_provider
        self.blob_storage = blob_storage
        self.lock = lock
        self.storage = StorageCleanupHelper(logger, graph_provider, config_service)
        self._reasons: Counter[str] = Counter()
        self._failures = 0

    async def run_all_orgs(self) -> bool:
        """True once every org is done; False when another replica leads or
        leadership was lost (the caller tries again later)."""
        if not await self.lock.try_acquire():
            return False
        try:
            with system("flat_storage_migration"):
                orgs = await self.graph_provider.get_all_orgs() or []
            skipped = False
            for org in orgs:
                org_id = org.get("id") or org.get("_key")
                if not org_id:
                    continue
                with for_org(str(org_id), job="flat_storage_migration"):
                    try:
                        if not await self.run_org(str(org_id)):
                            return False
                    except SecretUnavailable as e:
                        # This org's progress cannot be read (nor written over): the other orgs still move.
                        self.logger.warning("Flat storage migration for org %s skipped: its progress cannot be read (%s)", org_id, e.reason)
                        skipped = True
            return not skipped
        finally:
            await self.storage.close()

    async def run_org(self, org_id: str) -> bool:
        """False when leadership was lost part way; the next leader resumes."""
        progress = await self.config_service.get_config(_key(org_id), use_cache=False)
        if not isinstance(progress, dict):
            progress = {}
        if progress.get("done"):
            if not progress.get("failed") or "movedBefore" in progress:
                return True
            # Ended by a version that gave up on a run that moved nothing, and did not tell one from another.
            progress = {}
        headers, nodejs_endpoint, _ = await self.blob_storage._get_auth_and_config(org_id)
        self._reasons.clear()
        self._failures = 0
        while True:
            page = await self._flat_documents(nodejs_endpoint, headers, progress.get("after"))
            vrids = list(OrderedDict.fromkeys(
                (doc.get("documentName") or "").split("_", 1)[-1] for doc in page
            ))
            if vrids:
                counts = await self._move_page(org_id, nodejs_endpoint, headers, vrids)
                for name, value in counts.items():
                    progress[name] = int(progress.get(name) or 0) + value
                progress["after"] = page[-1]["_id"]
                progress["updatedAt"] = get_epoch_timestamp_in_ms()
                if not await self.lock.refresh():  # the lease first: a holder that lost it must not overwrite the new holder's progress
                    return False
                await self.config_service.update_config(_key(org_id), lambda _current: progress)
                if not await self.lock.refresh():
                    return False
            if len(page) < _PAGE:
                break
        return await self._finish_pass(org_id, progress)

    async def _finish_pass(self, org_id: str, progress: dict[str, Any]) -> bool:
        failed = int(progress.get("failed") or 0)
        passes = int(progress.get("passes") or 0) + 1
        moved_in_all = int(progress.get("movedBefore") or 0) + int(progress.get("moved") or 0)
        partly_moved = int(progress.get("partlyMoved") or 0)
        if failed and passes < MAX_PASSES:
            self.logger.warning(
                "Flat storage migration for org %s: %d copies failed to move; another pass (%d/%d)",
                org_id, failed, passes + 1, MAX_PASSES,
            )
            # Copies that moved left the flat listing, so the next pass sees only the rest.
            if not await self.lock.refresh():
                return False
            carried = {"passes": passes, "movedBefore": moved_in_all, "partlyMoved": partly_moved}
            await self.config_service.update_config(_key(org_id), lambda _current: carried)
            return await self.run_org(org_id)
        if failed and not moved_in_all and not partly_moved:
            # One shared cause, not a few bad copies: once it is fixed they can all move.
            if not await self.lock.refresh():
                return False
            moved_nothing = {"movedNothingAt": get_epoch_timestamp_in_ms()}
            await self.config_service.update_config(_key(org_id), lambda _current: moved_nothing)
            self.logger.error(
                "Flat storage migration for org %s moved nothing: %d with no record to own them, "
                "%d failed: %s; it runs again at the next start",
                org_id, int(progress.get("unowned") or 0), failed, self._reason_text(),
            )
            return True
        done = {**progress, "after": None, "passes": passes, "done": True}
        if not await self.lock.refresh():
            return False
        await self.config_service.update_config(_key(org_id), lambda _current: done)
        log = self.logger.error if failed else self.logger.info
        log(
            "Flat storage migration for org %s finished: %d moved, %d with no record to own them, "
            "%d failed%s",
            org_id, moved_in_all, int(done.get("unowned") or 0), failed,
            f": {self._reason_text()}; those are relocated when their records are indexed again" if failed else "",
        )
        return True

    def _note_failure(self, vrid: str, reason: str) -> None:
        self._count_failures(reason)
        if self._failures <= _NAMED_FAILURES:
            self.logger.warning("Flat copy of vrid %s left in place for now: %s", vrid, reason)

    def _count_failures(self, reason: str, copies: int = 1) -> None:
        self._failures += copies
        tracked = reason in self._reasons or len(self._reasons) < _MAX_TRACKED_REASONS
        self._reasons[reason if tracked else "other reasons"] += copies

    def _reason_text(self) -> str:
        return ", ".join(f"{reason} ({n})" for reason, n in self._reasons.most_common(_MAX_REASONS)) or "reason not recorded"

    async def _flat_documents(
        self, nodejs_endpoint: str, headers: dict[str, str], after: str | None,
    ) -> list[dict[str, Any]]:
        from app.modules.transformers.blob_storage import get_shared_session

        params = {"limit": str(_PAGE)}
        if after:
            params["after"] = after
        async with get_shared_session().get(
            f"{nodejs_endpoint}{Routes.STORAGE_FLAT_RECORD_DOCUMENTS.value}",
            headers=headers, params=params,
        ) as resp:
            if resp.status != HttpStatusCode.SUCCESS.value:
                raise Exception(f"listing flat documents failed: {resp.status}")
            return list((await resp.json()).get("documents") or [])

    async def _move_page(
        self, org_id: str, nodejs_endpoint: str, headers: dict[str, str], vrids: list[str],
    ) -> dict[str, int]:
        counts = {"moved": 0, "unowned": 0, "failed": 0, "partlyMoved": 0}
        try:
            holders = await self.graph_provider.get_virtual_record_holders(vrids, org_id)
        except Exception as e:
            self.logger.warning("Flat storage migration: could not read holders of a page: %s", e)
            self._count_failures(f"could not read the records holding them: {type(e).__name__}", len(vrids))
            counts["failed"] = len(vrids)
            return counts
        for vrid in vrids:
            held = holders.get(vrid) or []
            try:
                if len({h.get("connectorId") for h in held}) < 2:
                    outcome = await self._move_copy(org_id, nodejs_endpoint, headers, vrid, held, counts)
                else:
                    # The connector it goes to may be deleted meanwhile, and the others would lose it.
                    async with self.storage.handing_over(org_id) as handover:
                        held = (await self.graph_provider.get_virtual_record_holders([vrid], org_id)).get(vrid) or []
                        outcome = await self._move_copy(org_id, nodejs_endpoint, headers, vrid, held, counts, handover)
            except Exception as e:
                self._note_failure(vrid, f"{type(e).__name__}: {str(e)[:120]}")
                outcome = "failed"
            counts[outcome] += 1
        return counts

    async def _move_copy(
        self, org_id: str, nodejs_endpoint: str, headers: dict[str, str], vrid: str, holders: list[dict],
        counts: dict[str, int], handover: Handover | None = None,
    ) -> str:
        """``moved``, ``unowned`` or ``failed``."""
        from app.modules.transformers.blob_storage import get_shared_session

        owner = await self._owner(org_id, vrid, holders)
        if owner is None:
            return "unowned"
        path = await self.storage._owner_storage_path(owner)
        if not path:
            self._note_failure(vrid, "no storage path for the owning record")
            return "failed"
        if handover:
            handover.sending()
        try:
            result = await post_move_tree(
                get_shared_session(), nodejs_endpoint, headers, f"records/{vrid}", path,
                virtual_record_ids=[vrid],
            )
        except MoveTreeError as e:
            if handover:
                handover.answered(e.status_code)
            raise
        except Exception as e:
            if handover:
                handover.failed(e)
            raise
        if handover:
            handover.answered(HttpStatusCode.SUCCESS.value)
        if result.get("moved") and not result.get("failed"):
            return "moved"
        # A copy is several documents. One that moved only some is a failed copy, but not "moved nothing".
        if result.get("moved"):
            counts["partlyMoved"] += 1
        self._note_failure(
            vrid,
            "the storage service could not move every document" if result.get("failed")
            else "the storage service moved nothing",
        )
        return "failed"

    async def _owner(self, org_id: str, vrid: str, holders: list[dict]) -> dict | None:
        """The record the copy is filed under: the one it describes while that
        record still holds it, else the one storage hands shared content to."""
        holders = [h for h in holders if h.get("id")]
        if not holders:
            return None
        leaving = await self.storage.leaving_connectors(holders)
        if len(holders) > 1:
            stored = await record_artifact_reader(self.blob_storage).read_record(vrid, org_id)
            named = stored.get("id") if isinstance(stored, dict) else None
            for holder in holders:
                if holder["id"] == named and not holder.get("isDeleted") and holder.get("connectorId") not in leaving:
                    return holder
        return choose_storage_owner(holders, leaving)


async def run_flat_storage_migration(
    app_container: Any,  # noqa: ANN401
    graph_provider: Any,  # noqa: ANN401
    *,
    startup_grace_seconds: float = 180,
    retry_seconds: float = 600,
) -> None:
    """Run the migration on whichever replica holds the lock, until every org is done."""
    from app.modules.indexing.vector_membership_backfill import (
        VectorMembershipBackfillLeaderLock,
    )
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.messaging.utils import MessagingUtils

    logger = app_container.logger()
    config_service = app_container.config_service()
    owner = f"flat-storage-migration:{uuid4().hex}"
    await asyncio.sleep(startup_grace_seconds)
    while True:
        lock = None
        try:
            redis_config = await MessagingUtils._get_redis_config(app_container)
            lock = VectorMembershipBackfillLeaderLock(logger, redis_config, owner, key=LEADER_KEY)
            migration = FlatStorageMigration(
                logger, config_service, graph_provider,
                BlobStorage(logger, config_service, graph_provider), lock,
            )
            if await migration.run_all_orgs():
                return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Flat storage migration stopped; it resumes later: %s", e)
        finally:
            if lock is not None:
                await lock.release()
                await lock.close()
        await asyncio.sleep(retry_seconds)
