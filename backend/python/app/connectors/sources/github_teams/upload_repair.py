"""
Takes back what earlier versions stored of uploads of other repositories.

They fetched every upload an issue or pull request links with the connector's token, which opens the uploads of all
the repositories its account can read: a file became a record of the linking repository, an image part of its text.
``CommentsHelper`` no longer reads them. What is stored already goes here, once per repository: a sync point each,
which a full sync keeps, says how far that is. A repository that is not synced now is gone through when it is again.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    ProgressStatus,
)
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.models.blocks import BlockType
from app.models.entities import Record, RecordType
from app.modules.artifacts.reader import record_artifact_reader
from app.modules.transformers.blob_storage import BlobStorage
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.sources.external.github.github_async import UploadNotOfRepositoryError
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

from .comments import _is_github_attachment_url, attachment_url
from .constants import HTTP_NOT_FOUND

if TYPE_CHECKING:
    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
    from app.sources.external.github.github_async import GhObject

_GROUPS = ("-work-items", "-pull-requests")
_PAGE = 500
_CHECKS_AT_ONCE = 8
# After this many batches in a row without one clear answer, GitHub is not asked again before the next sync.
_SILENT_BATCHES = 3
# So many files without a clear answer are remembered one by one, and only they are asked about again; with more, all are.
_OPEN_AT_MOST = 1000
_ALL = "*"
# GitHub requests it takes to read one again: an issue and its comments; a pull request with its commits, comments,
# reviews and files.
_REQUESTS = {RecordType.TICKET.value: 2, RecordType.PULL_REQUEST.value: 6}
# What the texts that wait to be read again may cost together, over all repositories. A token has 5,000 requests an
# hour, and the syncs need theirs.
_REQUESTS_AT_MOST = 2000
# Stored texts looked at with one sync, some minutes' work: more would hold up the next one.
_TEXTS_AT_MOST = 20_000
_TEXTS_PAGE = 50
# Whole stored texts, images included, that are in memory at once.
_TEXTS_AT_ONCE = 4
# A text not read again a day after it was asked for is asked for once more: its event may be lost.
_LOST_AFTER_MS = 24 * 60 * 60 * 1000
_ON_THE_WAY = {ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value, ProgressStatus.IN_PROGRESS.value}


def _stored_upload(record: Record) -> str | None:
    """The address of the upload a file record holds the content of, None for any other record."""
    if record.record_type != RecordType.FILE.value or not record.virtual_record_id:
        return None
    url = attachment_url(str(record.trashed_external_record_id or record.external_record_id or ""))
    return url if _is_github_attachment_url(url) else None


def _holds_image(stored: dict[str, Any] | None) -> bool:
    """Whether a stored text holds a picture: every one comes from an upload, as no other image is ever fetched."""
    content = (stored or {}).get("block_containers") or {}
    return any(
        part.get("type") == BlockType.IMAGE.value or "data:image/" in str(part.get("data") or "")
        for part in (*(content.get("blocks") or ()), *(content.get("block_groups") or ()))
    )


class UploadRepair:
    """One sync's share of the repair. A personal connector needs none: its creator alone reads what it stored."""

    def __init__(self, connector: GitHubTeamsConnector) -> None:
        self.c = connector
        self.logger = connector.logger
        self._silent = 0

    @staticmethod
    def _key(repo: GhObject) -> str:
        return generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, f"{repo.id}-uploads", "")

    async def _state(self, repo: GhObject) -> dict[str, Any]:
        return await self.c.record_sync_point.read_sync_point(self._key(repo)) or {}

    async def _save(self, repo: GhObject, state: dict[str, Any], waiting: dict[str, int]) -> None:
        await self.c.record_sync_point.update_sync_point(
            self._key(repo), {**state, "keepOnFullSync": True, "waiting": json.dumps(waiting)})

    async def check_files(self, repo: GhObject) -> bool:
        """Delete the stored files GitHub does not name as this repository's own; False when that failed.

        For good, and in the trash too: linked again, a file comes back from there with its content. Whether the
        repository is public now does not matter, only where the file was uploaded. The issues and pull requests that
        link a deleted file are read again. A file GitHub gives no clear answer for stays, and the next sync asks again;
        so does one it does not find, which goes when two syncs in a row say so: this check is made once, and one bad
        hour at GitHub must not take the repository's own files.
        """
        try:
            if getattr(self.c, "scope", None) != "personal":
                await self._check_files(repo)
            return True
        except Exception as e:
            error_class.log_skipped_failure(
                self.logger, "github.repo_step_failed", e, step="stored_files", repo=repo.full_name, repo_id=repo.id,
            )
            return False

    async def _check_files(self, repo: GhObject) -> None:
        c = self.c
        stored = await self._state(repo)
        if stored.get("filesChecked"):
            return
        now = get_epoch_timestamp_in_ms()
        # Record id -> whether GitHub did not find the file last time.
        still_open: dict[str, bool] = json.loads(stored.get("open") or "{}")
        unread: dict[str, bool] = {}
        if still_open and _ALL not in still_open:
            texts = True
            typed = await c.data_entities_processor.get_typed_records_by_ids(list(still_open), raise_on_error=True)
            files = list(typed.values())
            # Left out are the deleted ones, which are done, and any that is stored and cannot be built: it stays open.
            unread = {i: missing for i, missing in still_open.items() if i not in typed and await self._document(i) is not None}
        else:
            files, texts = await self._stored_files(repo)
        foreign, unclear = await self._not_own(files, repo.id, still_open)
        unclear |= unread
        waiting: dict[str, int] = json.loads(stored.get("waiting") or "{}")
        state = {
            "filesChecked": False, "open": stored.get("open") or "", "since": stored.get("since") or now,
            "after": stored.get("after") or "",
            # With no issue or pull request stored yet there is no text of an earlier version to look at.
            "group": stored.get("group") or (0 if texts else len(_GROUPS)),
        }
        if foreign:
            keys = dict.fromkeys(r.parent_external_record_id for r in foreign if r.is_deleted is not True)
            found = [
                await c.data_entities_processor.get_typed_record_by_external_id(c.connector_id, key, raise_on_error=True)
                for key in keys if key
            ]
            parents = [p for p in found if p is not None]
            # Noted first: once the files are gone, nothing else tells what linked them.
            await self._save(repo, state, waiting | dict.fromkeys((p.id for p in parents), 0))
            await c.record_remover.remove_records(foreign, for_good=True)
            waiting |= await self._read_again(parents)
            self.logger.info("Deleted %s stored file(s) in %s that GitHub does not name as this repository's own; "
                             "reading %s issue(s) and pull request(s) again", len(foreign), repo.id, len(parents))
        if unclear:
            self.logger.warning("GitHub gave no clear answer for %s stored file(s) in %s; the next sync asks again", len(unclear), repo.id)
        kept = unclear if len(unclear) <= _OPEN_AT_MOST else {_ALL: any(unclear.values())}
        await self._save(repo, {**state, "filesChecked": not unclear, "open": json.dumps(kept)}, waiting)

    async def _stored_files(self, repo: GhObject) -> tuple[list[Record], bool]:
        """The repository's stored files, and whether any issue or pull request is stored; the trash counts."""
        c = self.c
        files: list[Record] = []
        texts = False
        for suffix in _GROUPS:
            after: str | None = None
            while True:
                page = await c.data_entities_processor.get_records_in_record_group(
                    c.connector_id, f"{repo.id}{suffix}", _PAGE, after, visibility=RecordVisibility.ALL,
                )
                texts = texts or any(r.record_type != RecordType.FILE.value for r in page)
                files.extend(r for r in page if _stored_upload(r))
                if len(page) < _PAGE:
                    break
                after = page[-1].id
        return files, texts

    async def _not_own(
        self, files: list[Record], repo_id: int, before: dict[str, bool],
    ) -> tuple[list[Record], dict[str, bool]]:
        """The files that are not the repository's own, and those that stay open, as ``check_files`` keeps them."""
        c = self.c
        foreign: list[Record] = []
        still_open: dict[str, bool] = {}
        asked = [(r, url) for r in files if (url := _stored_upload(r))]
        for start in range(0, len(asked), _CHECKS_AT_ONCE):
            batch = asked[start:start + _CHECKS_AT_ONCE]
            if self._silent >= _SILENT_BATCHES:
                still_open |= {r.id: before.get(r.id, False) for r, _ in batch}
                continue
            answers = await asyncio.gather(*(
                c.runtime.ds_call(c.data_source.check_attachment, url, repository_id=repo_id) for _, url in batch
            ))
            silent = 0
            for (r, _), a in zip(batch, answers):
                missing = a.status_code == HTTP_NOT_FOUND
                if a.exception_type == UploadNotOfRepositoryError.__name__ or (missing and before.get(r.id, before.get(_ALL))):
                    foreign.append(r)
                elif not a.success:
                    still_open[r.id] = missing
                    silent += not missing
            self._silent = self._silent + 1 if silent == len(batch) else 0
        return foreign, still_open

    async def read_texts_again(self, repos: list[GhObject]) -> None:
        """Have the issues and pull requests read again whose stored text holds an image.

        Whose an image is cannot be told (see ``embed_images_as_base64``), so each such text stored before the
        repository's files were checked is read once more. Which ones hold an image is seen in the stored text, at no
        GitHub request. Those that wait cost ``_REQUESTS_AT_MOST`` together; the next syncs go on from there. One is
        done when it was indexed after it was asked for: until then search still answers from the old text. One that a
        sync put in the trash is deleted for good: it is read anew when it is back.
        """
        c = self.c
        if getattr(c, "scope", None) == "personal" or c.run_state.rate_limited:
            return
        try:
            await self._read_texts_again(repos)
        except Exception as e:
            # The sync itself is complete; the next one goes on with the stored texts.
            error_class.log_skipped_part(self.logger, e, "Could not look for images in the stored texts")

    async def _read_texts_again(self, repos: list[GhObject]) -> None:
        c = self.c
        free, look = _REQUESTS_AT_MOST, _TEXTS_AT_MOST
        for repo in repos:
            state = await self._state(repo)
            waiting: dict[str, int] = json.loads(state.get("waiting") or "{}")
            group, after = int(state.get("group") or 0), state.get("after") or None
            if not state.get("since") or (group == len(_GROUPS) and not waiting):
                continue
            try:
                waiting, cost = await self._still_waiting(waiting)
                free -= cost
                while group < len(_GROUPS) and free > 0 and look > 0:
                    now = get_epoch_timestamp_in_ms()
                    page = await c.data_entities_processor.get_records_in_record_group(
                        c.connector_id, f"{repo.id}{_GROUPS[group]}", _TEXTS_PAGE, after, visibility=RecordVisibility.ALL,
                    )
                    texts = [
                        r for r in page if r.record_type in _REQUESTS and r.virtual_record_id
                        and (r.created_at or 0) < state["since"] and r.id not in waiting
                    ]
                    look -= len(texts)
                    found = await self._with_image(texts)
                    await c.record_remover.remove_records(
                        [r for r in found if r.is_deleted is True and r.delete_source == DeleteSource.CONNECTOR], for_good=True)
                    live = [r for r in found if r.is_deleted is not True]
                    # Those this sync has queued already (changed, or back from the trash) are only noted. The others are
                    # noted as not asked for yet: queueing may break off, and the next sync must ask then.
                    waiting |= {r.id: now if r.indexing_status in _ON_THE_WAY else 0 for r in live}
                    waiting |= await self._read_again([r for r in live if r.indexing_status not in _ON_THE_WAY])
                    free -= sum(_REQUESTS[r.record_type] for r in live)
                    group, after = (group, page[-1].id) if len(page) == _TEXTS_PAGE else (group + 1, None)
            finally:
                await self._save(repo, {
                    **{k: state.get(k) for k in ("filesChecked", "open", "since")}, "group": group, "after": after or "",
                }, waiting)
            if waiting:
                self.logger.info("%s issue(s) and pull request(s) of %s wait to be read again for the images in their text",
                                 len(waiting), repo.id)

    async def _with_image(self, texts: list[Record]) -> list[Record]:
        """Those whose stored text holds an image. One that cannot be read counts, unless none can: then the storage is down.

        Raises when the graph does not say where the texts are stored: asked text by text, it answers that as if there
        were none, and an image would stay for good."""
        c = self.c
        if not texts:
            return []
        store = BlobStorage(self.logger, c.config_service, c.data_store_provider.graph_provider)
        places = await store.get_document_ids_by_virtual_record_ids([str(r.virtual_record_id) for r in texts], raise_on_error=True)
        reader = record_artifact_reader(store)
        found: list[Record] = []
        failed: list[BaseException] = []
        for start in range(0, len(texts), _TEXTS_AT_ONCE):
            batch = texts[start:start + _TEXTS_AT_ONCE]
            stored = await asyncio.gather(*(
                reader.read_record(
                    str(r.virtual_record_id), c.data_entities_processor.org_id, lookup=places[str(r.virtual_record_id)])
                for r in batch
            ), return_exceptions=True)
            failed.extend(s for s in stored if isinstance(s, BaseException))
            found.extend(r for r, s in zip(batch, stored) if isinstance(s, BaseException) or _holds_image(s))
        if len(failed) == len(texts) > 1:
            raise failed[0]
        return found

    async def _read_again(self, records: list[Record]) -> dict[str, int]:
        """Queue records to be read from GitHub again: their ids with the time, 0 for one that did not reach the queue."""
        now = get_epoch_timestamp_in_ms()
        queued = set(await self.c.data_entities_processor.reindex_existing_records(records)) if records else set()
        return {r.id: now if r.id in queued else 0 for r in records}

    async def _still_waiting(self, waiting: dict[str, int]) -> tuple[dict[str, int], int]:
        """``waiting`` without the records read since, and the requests it still takes. One whose reading failed or got
        lost is asked for again; one in the trash only stays noted, for when it comes back."""
        c, now = self.c, get_epoch_timestamp_in_ms()
        left, again, cost = {}, [], 0
        for record_id, asked_at in waiting.items():
            doc = await self._document(record_id)
            if doc is None or (asked_at and (doc.get("lastIndexTimestamp") or 0) >= asked_at):
                continue
            if doc.get("isDeleted") is True:
                left[record_id] = asked_at
                continue
            cost += _REQUESTS.get(str(doc.get("recordType")), 0)
            if not asked_at or doc.get("indexingStatus") == ProgressStatus.FAILED.value or now - asked_at > _LOST_AFTER_MS:
                again.append(record_id)
            else:
                left[record_id] = asked_at
        records = await c.data_entities_processor.get_typed_records_by_ids(again, raise_on_error=True)
        # One that is stored and cannot be built is left out there: it goes on waiting.
        return left | dict.fromkeys(again, 0) | await self._read_again(list(records.values())), cost

    async def _document(self, record_id: str) -> dict[str, Any] | None:
        """The stored record, None when there is none; raises when it cannot be read."""
        return await self.c.data_store_provider.graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
