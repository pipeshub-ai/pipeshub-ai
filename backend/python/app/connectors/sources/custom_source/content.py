"""The files of a custom source: how they are sent, checked, attached to an item and let go.

Every file has one row, in ``waiting``, ``ready``, ``kept`` or ``removing``. Each
move is conditional, and the row is written before the file, so a crash leaves a
row that clean-up finds and never a file without one. A ``kept`` file has a
second row, found by its document id, because that is all that is known of a
file when its item drops it.

``updated_at`` of an unfinished row says when clean-up is to take it: a day
after it. A source's and an org's ownership are checked here; the storage
service does not check them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar
from weakref import WeakKeyDictionary

from app.config.constants.arangodb import MimeTypes
from app.config.constants.service import config_node_constants
from app.config.file_types import by_extension, mime_for_extension
from app.connectors.sources.custom_source import busy, contract, rules
from app.connectors.sources.custom_source.model import Body, IngestContext, Problem
from app.connectors.sources.custom_source.upload_storage import (
    CANNOT_STORE,
    CANNOT_STORE_MESSAGE,
    StorageBusy,
    StorageElsewhere,
    StorageRejected,
    UploadStorage,
)
from app.connectors.sources.custom_source.writer import (
    RequestRefused,
    Stored,
    _check_source,
)
from app.core.org_context import spawn_in_request
from app.services.graph_db.ingest_rows import IngestRows, UploadRow
from harness_core.contracts.canonical_json import canonical_json, canonical_sha256

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

logger = logging.getLogger(__name__)

_DAY_MS = contract.LIMITS["uploadSeconds"] * 1000
_MAX_AGE_MS = contract.LIMITS["uploadMaxSeconds"] * 1000
_LINK_MS = contract.LIMITS["uploadLinkSeconds"] * 1000
#: How long after a link ends, and after a removal, something may still be arriving.
GRACE_MS = 5 * 60 * 1000
_AT_ONCE = 10
#: Upload ids tried for one file: an earlier one may be on its way out.
_IDS_PER_FILE = 4
_TRIES = 10
_REF = "cref_"
_REF_PURPOSE = b"pipeshub/custom-source/content-ref/v1"
_DOCUMENT_ROW = "doc_"
#: A row that only has the file as it was sent deleted once more, after its link has ended.
TEMPORARY_ROW = "tmp_"
_REFUSED = {
    "not_found": "not_uploaded",
    "hash_mismatch": "not_uploaded",
    "size_mismatch": "size_mismatch",
    "type_mismatch": "type_not_allowed",
}
_REJECTED = {413: "file_too_large", 415: "type_not_allowed", 422: "not_uploaded", CANNOT_STORE: "not_supported_yet"}

T = TypeVar("T")


@dataclass(frozen=True)
class Waiting:
    upload_id: str
    method: str
    url: str
    headers: dict[str, str]
    expires_in_seconds: int


@dataclass(frozen=True)
class Ready:
    upload_id: str
    content_ref: str


@dataclass(frozen=True)
class Unchanged:
    upload_id: str


@dataclass(frozen=True)
class Aborted:
    upload_id: str


@dataclass(frozen=True)
class _File:
    """One file asked for: of which item, and what it is."""

    owner_id: str
    name: str
    size: int
    sha256: str

    @property
    def extension(self) -> str:
        return _extension(self.name)


def removal_due(link_until: int | None, now_ms: int) -> int:
    """``updated_at`` for a row going to ``removing``: clean-up takes it once no link can write, and nothing that
    was under way can still arrive."""
    return max(link_until or 0, now_ms) + GRACE_MS - _DAY_MS


def copy_name(row: UploadRow) -> str:
    """The name of this life of an upload's checked copy. The same file asked again after its row has gone has the
    same upload id, and nothing still under way for the earlier one may reach its copy."""
    return f"checked-{row.created_at}"


def _rejected(error: StorageRejected) -> Problem:
    """One file's refusal, which does not decide the others of its request."""
    logger.warning("custom source: storage refused a file with %d", error.status)
    code = _REJECTED.get(error.status)
    if error.status == CANNOT_STORE:
        return Problem(code, False, {"message": CANNOT_STORE_MESSAGE})
    return _later() if code is None else _problem(code)


def _extension(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _stored(row: UploadRow) -> Stored:
    """``row``'s name ends in one of ``contract.FILE_TYPES``, each of which has a type."""
    name = row.file_name
    ending = _extension(name)
    kind = by_extension(ending)
    # Never a stand-in: a binary file stored as text is read as text and damaged.
    mime_type = mime_for_extension(ending) or (kind.mimes[0] if kind.mimes else kind.alias_mime)
    return Stored(row.upload_id, row.document_id, row.size, row.sha256, name, mime_type)


def _problem(code: str) -> Problem:
    return Problem(code, contract.ENTRY_CODES[code])


def _later(error: StorageBusy | None = None) -> Problem:
    return Problem("not_processed", True, {} if error is None else {"storage": error.status or 0})


def _nothing_got_through(results: Sequence[object]) -> None:
    """A request of which storage could take no entry at all is refused as a whole, so the client waits."""
    if results and all(isinstance(r, Problem) and "storage" in r.details for r in results):
        raise RequestRefused("too_many_requests" if all(r.details["storage"] == 429 for r in results) else "server_busy")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class Content:
    """``store`` opens graph transactions, ``rows`` is the store of the upload rows."""

    def __init__(
        self,
        store: Any,  # noqa: ANN401 - DataStoreProvider
        rows: IngestRows,
        storage: UploadStorage,
        config_service: Any,  # noqa: ANN401
        *,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        budget_seconds: float = contract.LIMITS["serverSeconds"],
    ) -> None:
        self._store = store
        self._rows = rows
        self._storage = storage
        self._config = config_service
        self._now = now_ms
        self._budget = budget_seconds
        #: Per request: the source's unfinished uploads and the org's declared bytes, read once.
        self._totals_of: WeakKeyDictionary[IngestContext, list[int]] = WeakKeyDictionary()

    # -- the client's requests ---------------------------------------------------------------------------------

    async def start(
        self, ctx: IngestContext, uploads: Sequence[contract.UploadEntry],
    ) -> list[Waiting | Ready | Unchanged | Problem]:
        """A link for each file that has to be sent, in the order asked."""
        await self._must_store(ctx)
        limit = await self._storage.upload_limit()
        results: list[Any] = [None] * len(uploads)
        asked: dict[int, _File] = {}
        for i, entry in enumerate(uploads):
            file = _File(
                rules.internal_id(ctx.org_id, ctx.connector_id, "item", entry.id),
                entry.fileName, entry.size, entry.sha256,
            )
            if file.extension not in contract.FILE_TYPES:
                results[i] = _problem("type_not_allowed")
            elif file.size > limit:
                results[i] = _problem("file_too_large")
            else:
                asked[i] = file
        planned = await self._plan(ctx, list(asked.values()), inline=False)
        gate = asyncio.Semaphore(_AT_ONCE)
        deadline = asyncio.get_running_loop().time() + self._budget

        async def answer(i: int, file: _File) -> None:
            row = planned[file]
            if row is None:
                results[i] = _later()
            elif isinstance(row, Problem):
                results[i] = row
            elif row.state == "kept":
                results[i] = Unchanged(row.upload_id)
            elif row.state == "ready":
                results[i] = Ready(row.upload_id, await self._content_ref(row))
            else:
                async with gate:
                    left = deadline - asyncio.get_running_loop().time()
                    try:
                        results[i] = await asyncio.wait_for(self._link(ctx, row, file), left) if left > 0 else _later()
                    except TimeoutError:
                        results[i] = _later()

        await asyncio.gather(*(answer(i, file) for i, file in asked.items()))
        _nothing_got_through(results)
        return results

    async def finish(self, ctx: IngestContext, upload_ids: Sequence[str]) -> list[Ready | Problem]:
        """Check the files that were sent; a ``contentRef`` for each that is what was declared."""
        rows = await self._own_rows(ctx, upload_ids)
        deadline = asyncio.get_running_loop().time() + self._budget
        gate = asyncio.Semaphore(_AT_ONCE)

        async def one(upload_id: str) -> Ready | Problem:
            row = rows.get(upload_id)
            if row is None or row.state == "removing":
                return _problem("upload_not_found")
            if row.state != "waiting":
                return Ready(upload_id, await self._content_ref(row))
            async with gate:
                left = deadline - asyncio.get_running_loop().time()
                if left <= 0:
                    return _later()
                try:
                    return await asyncio.wait_for(self._check(ctx, row, left), left)
                except StorageBusy as error:
                    return _later(error)
                except TimeoutError:
                    return _later()
                except Exception as error:
                    # This file's turn, not the others'.
                    if self.lost_its_turn(error):
                        return _later()
                    raise

        each = list(dict.fromkeys(upload_ids))
        done = dict(zip(each, await asyncio.gather(*map(one, each))))
        results = [done[u] for u in upload_ids]
        _nothing_got_through(results)
        return results

    async def abort(self, ctx: IngestContext, upload_ids: Sequence[str]) -> list[Aborted | Problem]:
        """Remove unfinished uploads now. A file that belongs to an item is not one of them."""
        now = self._now()

        async def work(tx: Any) -> dict[str, UploadRow]:  # noqa: ANN401
            await self._check_source(tx, ctx)
            removing: dict[str, UploadRow] = {}
            for row in (await self._read(tx, ctx, upload_ids)).values():
                if row.state == "removing":
                    removing[row.upload_id] = row
                elif row.state != "kept":
                    held = await self.hold(tx, row)
                    if held is not None and await self._rows.move_upload(
                        tx.txn, ctx.org_id, ctx.connector_id, held.upload_id, held.state, "removing",
                        updated_at=removal_due(held.link_until, now),
                    ):
                        removing[row.upload_id] = held
            return removing

        removing = await self._in_tx(work)
        await self._delete_now(list(removing.values()))
        return [Aborted(u) if u in removing else _problem("upload_not_found") for u in upload_ids]

    async def _delete_now(self, rows: Sequence[UploadRow]) -> None:
        """As many as the time allows; clean-up has the rows and takes the rest."""
        gate = asyncio.Semaphore(_AT_ONCE)

        async def drop(row: UploadRow) -> None:
            async with gate:
                try:
                    await self.delete_files(row)
                except (StorageBusy, StorageRejected):
                    logger.warning("custom source %s: an aborted upload is left to clean-up", row.connector_id)

        if rows:
            _, pending = await asyncio.wait([spawn_in_request(drop(r), name="custom-source-abort") for r in rows], timeout=self._budget)
            for task in pending:
                task.cancel()

    async def read_ref(self, ctx: IngestContext, owner_id: str, ref: str) -> Stored:
        """The checked file behind a ``contentRef`` sent for the item whose ledger id is ``owner_id``. Every way of
        being wrong gives the one answer."""
        refused = RequestRefused("content_ref_invalid")
        key = await self._ref_key()
        try:
            body, mac = ref.removeprefix(_REF).split(".")
            if not ref.startswith(_REF) or not hmac.compare_digest(mac, _b64(hmac.digest(key, body.encode(), "sha256"))):
                raise refused
            org, connector, owner, upload_id, document_id, sha256, expires = json.loads(
                base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
            )
        except (ValueError, TypeError) as error:
            raise refused from error
        if (org, connector, owner) != (ctx.org_id, ctx.connector_id, owner_id) or expires <= self._now():
            raise refused
        row = (await self._own_rows(ctx, [upload_id])).get(upload_id)
        if row is None or row.state not in ("ready", "kept") or (row.document_id, row.sha256) != (document_id, sha256):
            raise refused
        if _extension(row.file_name) not in contract.FILE_TYPES:
            raise refused
        return _stored(row)

    # -- the writer's side -------------------------------------------------------------------------------------

    async def store_inline(self, ctx: IngestContext, owner_id: str, body: Body) -> Stored:
        """Store the text or blocks of the item whose ledger id is ``owner_id``, as ``ready``."""
        await self._must_store(ctx)
        if body.kind == "text":
            ending, data = contract.TEXT_ENDINGS[body.mime_type or "text/plain"], str(body.data).encode()
        else:
            ending = "json"
            data = canonical_json(body.data)
        file = _File(owner_id, f"content.{ending}", len(data), hashlib.sha256(data).hexdigest())
        row = (await self._plan(ctx, [file], inline=True))[file]
        if not isinstance(row, UploadRow):
            raise RequestRefused("server_busy")
        if row.state == "waiting":
            try:
                # This service sends the bytes, so the link must be one it can reach.
                await self._storage.put(await self._sign(ctx, row, file.extension, forServer=True), data)
                checked = await self._check(ctx, row, self._budget)
            except StorageBusy as error:
                raise RequestRefused("too_many_requests" if error.status == 429 else "server_busy") from error
            if isinstance(checked, Problem):
                raise RuntimeError(f"stored content was refused: {checked.code}")
            row = (await self._own_rows(ctx, [row.upload_id]))[row.upload_id]
        stored = _stored(row)
        return stored if body.kind == "text" else replace(stored, mime_type=MimeTypes.BLOCKS.value)

    async def keep(
        self, tx: Any, org_id: str, connector_id: str, upload_id: str, document_id: str,  # noqa: ANN401
    ) -> None:
        """``ready`` to ``kept``, in the transaction that attaches ``document_id``. A file already kept with that
        document stays as it is. Raises when the upload is neither."""
        row = (await self._rows.read_uploads(tx.txn, org_id, connector_id, [upload_id])).get(upload_id)
        if row is not None and row.document_id == document_id:
            now = self._now()
            if await self._rows.move_upload(tx.txn, org_id, connector_id, upload_id, "ready", "kept"):
                await self._rows.add_uploads(tx.txn, org_id, [
                    UploadRow(
                        org_id, connector_id, _DOCUMENT_ROW + document_id, row.owner_id, "kept", now, now,
                        document_id=document_id, file_name=upload_id,
                    ),
                    UploadRow(
                        org_id, connector_id, f"{TEMPORARY_ROW}{upload_id}_{row.created_at}", row.owner_id,
                        "removing", now, removal_due(row.link_until, now), file_name=upload_id,
                        link_until=row.link_until,
                    ),
                ])
                return
            if await self._rows.move_upload(tx.txn, org_id, connector_id, upload_id, "kept", "kept"):
                # The item holds it already. Its caller must not drop it as the file it replaces.
                tx._held_again = {*getattr(tx, "_held_again", ()), document_id}
                return
        raise RuntimeError("the upload is not ready any more")

    async def release(self, tx: Any, org_id: str, connector_id: str, document_id: str) -> None:  # noqa: ANN401
        """The upload behind ``document_id`` goes to ``removing``, in the transaction that drops it."""
        if document_id in getattr(tx, "_held_again", ()):
            tx._held_again -= {document_id}
            return
        found_id = _DOCUMENT_ROW + document_id
        found = (await self._rows.read_uploads(tx.txn, org_id, connector_id, [found_id])).get(found_id)
        if found is None:
            logger.warning("custom source %s: no upload row for document %s", connector_id, document_id)
            return
        row = (await self._rows.read_uploads(tx.txn, org_id, connector_id, [found.file_name])).get(found.file_name)
        if row is not None:
            # Its link may not have ended: it may have been checked minutes ago.
            await self._rows.move_upload(
                tx.txn, org_id, connector_id, row.upload_id, "kept", "removing",
                updated_at=removal_due(row.link_until, self._now()),
            )
        await self._rows.move_upload(tx.txn, org_id, connector_id, found_id, "kept", "removing")
        await self._rows.delete_uploads(tx.txn, org_id, connector_id, [found_id])

    async def hold(self, tx: Any, row: UploadRow) -> UploadRow | None:  # noqa: ANN401
        """Lock ``row`` in ``tx`` and read it again, so that what is decided from it stays true; None when its state
        has moved on."""
        if not await self._rows.move_upload(
            tx.txn, row.org_id, row.connector_id, row.upload_id, row.state, row.state,
        ):
            return None
        found = await self._rows.read_uploads(tx.txn, row.org_id, row.connector_id, [row.upload_id])
        return found.get(row.upload_id)

    async def delete_files(self, row: UploadRow) -> None:
        """Delete what was sent and this life's checked copy. Repeatable. ``StorageElsewhere`` when one of them is on a
        storage that is not the one in use; the other is deleted all the same."""
        temporary = row.upload_id.startswith(TEMPORARY_ROW)
        upload_id = row.file_name if temporary else row.upload_id
        elsewhere: StorageElsewhere | None = None
        for copy in ({},) if temporary else ({}, {"copyId": copy_name(row)}):
            try:
                await self._storage.delete(row.org_id, connectorId=row.connector_id, uploadId=upload_id, **copy)
            except StorageElsewhere as error:
                elsewhere = error
        if elsewhere is not None:
            raise elsewhere

    async def _must_store(self, ctx: IngestContext) -> None:
        """Before any row is made: where storage cannot keep an upload, no client is given a link or told to wait."""
        if not await self._storage.can_store(ctx.org_id):
            raise RequestRefused("not_supported_yet", CANNOT_STORE_MESSAGE)

    # -- inside ------------------------------------------------------------------------------------------------

    def lost_its_turn(self, error: Exception) -> bool:
        """Whether nothing was written because another write held the rows: the same request is worth sending again."""
        provider = self._store.graph_provider
        return provider.is_write_conflict(error) or provider.is_transient_error(error, explicit=True)

    async def _in_tx(self, work: Callable[[Any], Awaitable[T]]) -> T:
        # A lock that does not come in time costs seconds a try, so the time is bounded as well as the tries.
        tries = busy.Tries()
        for attempt in range(1, _TRIES):
            tries.begin()
            try:
                async with self._store.transaction(explicit=True) as tx:
                    return await work(tx)
            except Exception as error:
                if not self.lost_its_turn(error) or not tries.again():
                    raise
                await asyncio.sleep(0.02 * attempt)
        async with self._store.transaction(explicit=True) as tx:
            return await work(tx)

    async def _check_source(self, tx: Any, ctx: IngestContext) -> None:  # noqa: ANN401
        """The source is this org's, takes pushes and knows this client. The write makes it take turns with a delete."""
        _check_source(ctx, await self._rows.touch_source(tx.txn, ctx.org_id, ctx.connector_id, {}))

    async def _read(self, tx: Any, ctx: IngestContext, upload_ids: Sequence[str]) -> dict[str, UploadRow]:  # noqa: ANN401
        """The source's own uploads among these ids."""
        ids = [u for u in dict.fromkeys(upload_ids) if u.startswith("up_")]
        return await self._rows.read_uploads(tx.txn, ctx.org_id, ctx.connector_id, ids) if ids else {}

    async def _own_rows(self, ctx: IngestContext, upload_ids: Sequence[str]) -> dict[str, UploadRow]:
        async def work(tx: Any) -> dict[str, UploadRow]:  # noqa: ANN401
            await self._check_source(tx, ctx)
            return await self._read(tx, ctx, upload_ids)

        return await self._in_tx(work)

    async def _plan(
        self, ctx: IngestContext, files: Sequence[_File], *, inline: bool,
    ) -> dict[_File, UploadRow | Problem | None]:
        """Each file's row, made or given another day. None when every id for it is on its way out.

        A file a client names again is the one its item may already hold (``kept``); inline content is stored anew,
        since the writer then releases the document it replaces."""
        if not files:
            return {}
        cap = contract.LIMITS["unfinishedUploads"]
        totals = await self._totals(ctx, files)
        now = self._now()
        added: list[UploadRow] = []

        async def work(tx: Any) -> dict[_File, UploadRow | Problem | None]:  # noqa: ANN401
            await self._check_source(tx, ctx)
            ids = {f: self._ids(ctx, f, inline=inline) for f in files}
            rows = await self._read(tx, ctx, [u for of_file in ids.values() for u in of_file])
            mine, declared = totals
            planned: dict[_File, UploadRow | Problem | None] = {}
            new: list[UploadRow] = []
            for file, candidates in ids.items():
                planned[file] = None
                for upload_id in candidates:
                    row = rows.get(upload_id)
                    if row is None:
                        if mine >= cap or declared + file.size > contract.LIMITS["unfinishedUploadBytesPerOrg"]:
                            planned[file] = _problem("too_many_uploads")
                            break
                        mine, declared = mine + 1, declared + file.size
                        row = UploadRow(
                            ctx.org_id, ctx.connector_id, upload_id, file.owner_id, "waiting", now, now,
                            file_name=file.name, size=file.size, sha256=file.sha256, link_until=now + _LINK_MS,
                        )
                        new.append(row)
                    elif row.state == "removing" or (inline and row.state == "kept") \
                            or (row.state != "kept" and now >= row.created_at + _MAX_AGE_MS):
                        continue
                    elif row.state != "kept":
                        again = min(now, row.created_at + _MAX_AGE_MS - _DAY_MS)
                        link_until = now + _LINK_MS if row.state == "waiting" else row.link_until
                        if not await self._rows.move_upload(
                            tx.txn, ctx.org_id, ctx.connector_id, upload_id, row.state, row.state,
                            updated_at=again, link_until=link_until,
                        ):
                            continue
                        row = replace(row, updated_at=again, link_until=link_until)
                    planned[file] = row
                    break
            if new:
                await self._rows.add_uploads(tx.txn, ctx.org_id, new)
            added[:] = new
            return planned

        planned = await self._in_tx(work)
        totals[0] += len(added)
        totals[1] += sum(r.size for r in added)
        return planned

    async def _totals(self, ctx: IngestContext, files: Sequence[_File]) -> list[int]:
        """Read once per request, outside its transactions, so requests running at once can pass a limit. Read again
        before refusing: what was added here may since have been kept."""
        totals = self._totals_of.get(ctx)
        if totals is None or totals[0] + len(files) > contract.LIMITS["unfinishedUploads"] \
                or totals[1] + sum(f.size for f in files) > contract.LIMITS["unfinishedUploadBytesPerOrg"]:
            mine, _ = await self._rows.upload_totals(ctx.org_id, ctx.connector_id)
            _, declared = await self._rows.upload_totals(ctx.org_id, None)
            totals = self._totals_of[ctx] = [mine, declared]
        return totals

    def _ids(self, ctx: IngestContext, file: _File, *, inline: bool) -> list[str]:
        """The same file asked again has the same id, so a client that lost the answer makes nothing new."""
        stem = "up_" + canonical_sha256([ctx.org_id, ctx.connector_id, file.owner_id, file.name, file.size, file.sha256])[:40]
        ids = [f"{stem}-{n}" for n in range(_IDS_PER_FILE)]
        # A text that changes back and forth is stored anew each time, and must never be refused for it.
        return [*ids, f"{stem}-{uuid.uuid4().hex[:8]}"] if inline else ids

    async def _sign(self, ctx: IngestContext, row: UploadRow, extension: str, **own: bool) -> dict[str, Any]:
        return await self._storage.sign(
            ctx.org_id, connectorId=ctx.connector_id, uploadId=row.upload_id, extension=extension,
            size=row.size, sha256=row.sha256, **own,
        )

    async def _link(self, ctx: IngestContext, row: UploadRow, file: _File) -> Waiting | Problem:
        try:
            link = await self._sign(ctx, row, file.extension)
        except StorageBusy as error:
            return _later(error)
        except StorageRejected as error:
            return _rejected(error)
        return Waiting(
            row.upload_id, link["method"], link["url"], link["headers"], contract.LIMITS["uploadLinkSeconds"],
        )

    async def _check(self, ctx: IngestContext, row: UploadRow, timeout: float) -> Ready | Problem:
        """Have storage copy and check what was sent, then ``waiting`` to ``ready``."""
        try:
            answer = await self._storage.finish(
                ctx.org_id, timeout=timeout, connectorId=ctx.connector_id, uploadId=row.upload_id,
                copyId=copy_name(row), extension=_File(row.owner_id, row.file_name, row.size, row.sha256).extension,
                size=row.size, sha256=row.sha256,
            )
        except StorageRejected as error:
            return _rejected(error)
        if answer["status"] != "ready":
            return _problem(_REFUSED[answer["status"]])
        document_id = answer["documentId"]
        at = min(self._now(), row.created_at + _MAX_AGE_MS - _DAY_MS)

        async def work(tx: Any) -> UploadRow | None:  # noqa: ANN401
            await self._check_source(tx, ctx)
            current = (await self._read(tx, ctx, [row.upload_id])).get(row.upload_id)
            if current is not None and current.state == "waiting":
                current = await self.hold(tx, current)
                # A later life of this id is another upload: this answer is not about it.
                if current is not None and current.created_at == row.created_at:
                    await self._rows.move_upload(
                        tx.txn, ctx.org_id, ctx.connector_id, row.upload_id, "waiting", "ready",
                        document_id=document_id, updated_at=at,
                    )
                    current = (await self._read(tx, ctx, [row.upload_id])).get(row.upload_id)
            return current

        now = await self._in_tx(work)
        if now is None or now.state not in ("ready", "kept") or now.document_id != document_id:
            # Removed while storage was copying: nothing else is going to name this copy.
            await self._storage.delete(
                ctx.org_id, connectorId=ctx.connector_id, uploadId=row.upload_id, copyId=copy_name(row),
            )
            return _problem("upload_not_found")
        try:
            # The checked copy is the file now. The link can still write, so clean-up deletes this again.
            await self._storage.delete(ctx.org_id, connectorId=ctx.connector_id, uploadId=row.upload_id)
        except (StorageBusy, StorageRejected):
            logger.warning("custom source %s: a sent file is left to clean-up", ctx.connector_id)
        return Ready(row.upload_id, await self._content_ref(now))

    async def _ref_key(self) -> bytes:
        keys = await self._config.get_config(config_node_constants.SECRET_KEYS.value)
        secret = (keys or {}).get("scopedJwtSecret")
        if not secret:
            raise RuntimeError("the signing secret is not configured")
        return hmac.digest(secret.encode(), _REF_PURPOSE, "sha256")

    async def _content_ref(self, row: UploadRow) -> str:
        """Names the org, source, item and document, and ends a day after the file was last asked for."""
        claims = [
            row.org_id, row.connector_id, row.owner_id, row.upload_id, row.document_id, row.sha256,
            # A kept file stays; a ref asked for it today works today.
            (self._now() if row.state == "kept" else row.updated_at) + _DAY_MS,
        ]
        body = _b64(json.dumps(claims, separators=(",", ":")).encode())
        return f"{_REF}{body}.{_b64(hmac.digest(await self._ref_key(), body.encode(), 'sha256'))}"


__all__ = [
    "GRACE_MS", "TEMPORARY_ROW", "Aborted", "Content", "Ready", "Unchanged", "Waiting", "copy_name", "removal_due",
]
