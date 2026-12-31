"""``chatAbandonedUploads``: chat uploads no message ever carried, and those only deleted chats carry.

An upload written untracked (no ``awaitingSend`` field: the org's harness is off, or it predates the field) is
never collected by the unsent-upload collector, so one that was uploaded and never sent stays in the graph and
storage for good. This task walks each org's chat uploads by key, takes the untracked ones older than
``abandonedUploadHours``, asks Node which of them a message carries (a deleted conversation's included) and erases
the rest, bytes first and the record last. When Node cannot answer, nothing of that page is erased. Ships in dry-run.

An upload, tracked or not, that only deleted chats carry is erased too: a chat's delete takes its files along, and
this finds what that left (it failed, somebody else than the chat's owner uploaded it, the chat went with its agent
or project, or was deleted by a release that kept the files). Its person asked for that delete, so it does not wait
for the task's dry run to be turned off; a dry run that is asked for keeps it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

import httpx

from app.api.middlewares.caller_role import nodejs_endpoint
from app.config.constants.arangodb import CollectionNames, Connectors
from app.config.constants.service import TokenScopes, config_node_constants
from app.core.org_context import for_org
from app.services.chat_attachments.erasure import AttachmentEraser
from app.services.chat_attachments.uploads import (
    AWAITING_SEND_FIELD,
    recorded_uploader,
    uploads_connector_id,
)
from app.services.janitor.task import BatchResult, JanitorContext
from app.utils.error_class import error_text
from app.utils.jwt import mint_service_token
from app.utils.request_context import inject_request_headers

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.config.configuration_service import ConfigurationService

TASK_NAME = "chatAbandonedUploads"
CARRIED_PATH = "/api/v1/conversations/internal/attachments/carried"
# Node's route takes at most this many ids per call.
PAGE = 200
_TIMEOUT_SECONDS = 30.0


class CarriedLookupError(Exception):
    """Node did not say which uploads a message carries; nothing may be erased on its silence."""


@dataclass(frozen=True)
class UploadUse:
    """Which of the asked uploads a message carries, and which of those only messages of deleted chats carry."""

    carried: frozenset[str]
    deleted_only: frozenset[str]


class CarriedLookup(Protocol):
    """Which of the records a message carries. A file someone else is noted to have put there is not."""

    async def __call__(
        self, org_id: str, record_ids: list[str], uploaders: Mapping[str, str] | None = None,
    ) -> set[str]: ...


class UseLookup(Protocol):
    """As ``CarriedLookup``, with the uploads that go with their deleted chats told apart."""

    async def __call__(self, org_id: str, record_ids: list[str], uploaders: Mapping[str, str]) -> UploadUse: ...


class EraseRecord(Protocol):
    async def __call__(self, org_id: str, record_id: str, record: dict[str, Any]) -> int: ...


class NodeCarriedLookup:
    def __init__(self, config_service: ConfigurationService) -> None:
        self._config = config_service

    async def __call__(
        self, org_id: str, record_ids: list[str], uploaders: Mapping[str, str] | None = None,
    ) -> set[str]:
        return set((await self.uses(org_id, record_ids, uploaders)).carried)

    async def uses(
        self, org_id: str, record_ids: list[str], uploaders: Mapping[str, str] | None = None,
    ) -> UploadUse:
        keys = await self._config.get_config(config_node_constants.SECRET_KEYS.value, use_cache=True)
        secret = keys.get("scopedJwtSecret") if isinstance(keys, dict) else None
        if not isinstance(secret, str) or not secret:
            raise CarriedLookupError("service secret unavailable")
        token = mint_service_token(secret, {"orgId": org_id, "scopes": [TokenScopes.CONVERSATION_ATTACHMENT_REFS.value]})
        url = f"{await nodejs_endpoint(self._config)}{CARRIED_PATH}"
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                response = await client.post(
                    url,
                    json={"recordIds": record_ids, **({"uploaders": dict(uploaders)} if uploaders else {})},
                    headers=inject_request_headers({"Authorization": f"Bearer {token}"}),
                )
        except httpx.HTTPError as exc:
            raise CarriedLookupError(type(exc).__name__) from exc
        if response.status_code != 200:
            raise CarriedLookupError(f"status {response.status_code}")
        # An answer that is not JSON (a proxy's HTML page) or not an object is no answer either.
        try:
            answer = response.json()
        except ValueError as exc:
            raise CarriedLookupError("unreadable answer") from exc
        carried = answer.get("carried") if isinstance(answer, dict) else None
        if not isinstance(carried, list):
            raise CarriedLookupError("malformed answer")
        # A Node of the release before does not say: nothing goes with a deleted chat until it does.
        deleted_only = answer.get("deletedOnly") or []
        if not isinstance(deleted_only, list):
            raise CarriedLookupError("malformed answer")
        return UploadUse(frozenset(map(str, carried)), frozenset(map(str, deleted_only)))


def recorded_uploaders(records: Iterable[tuple[str, Mapping[str, Any]]]) -> dict[str, str]:
    """The uploader of each record that names one."""
    return {key: uploader for key, record in records if (uploader := recorded_uploader(record))}


async def _nobody(_user_id: str, _record_ids: list[str]) -> set[str]:
    return set()


def _key(record: dict[str, Any]) -> str | None:
    key = record.get("_key") or record.get("id")
    return str(key) if key else None


class ChatAbandonedUploadsTask:
    name = TASK_NAME
    interval_seconds = 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ("abandonedUploadHours",)

    def __init__(self, uses: UseLookup | None = None, erase: EraseRecord | None = None) -> None:
        self._uses = uses
        self._erase = erase

    def _lookup(self, ctx: JanitorContext) -> UseLookup:
        return self._uses or NodeCarriedLookup(ctx.raw_config_service).uses

    def _eraser(self, ctx: JanitorContext) -> EraseRecord:
        if self._erase is not None:
            return self._erase
        from app.modules.transformers.blob_storage import BlobStorage

        blobs = BlobStorage(logger=ctx.logger, config_service=ctx.raw_config_service, graph_provider=ctx.graph_provider)
        return AttachmentEraser(ctx.graph_provider, cast("Any", blobs), _nobody).erase_record

    async def _org_ids(self, ctx: JanitorContext) -> list[str]:
        graph = cast("Any", ctx.graph_provider)
        # External orgs are accounts a connector synced; they hold no chats.
        orgs = await graph.get_all_orgs(active=False, raise_on_error=True)
        return sorted({str(o.get("_key") or o.get("id")) for o in orgs if o.get("_key") or o.get("id")})

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        if ctx.graph_provider is None:
            return BatchResult()
        orgs = ctx.cursor.get("orgs")
        if not isinstance(orgs, list) or not orgs:
            orgs = await self._org_ids(ctx)
            if not orgs:
                return BatchResult(cursor={})
            index, after = 0, None
        else:
            index = int(ctx.cursor.get("index") or 0)
            after = ctx.cursor.get("after") if isinstance(ctx.cursor.get("after"), str) else None
        if index >= len(orgs):
            return BatchResult(cursor={})
        org_id = str(orgs[index])
        cutoff = ctx.now_ms - ctx.settings.age_ms("abandonedUploadHours")
        result = BatchResult()
        with for_org(org_id, job=f"janitor.{self.name}"):
            records = await cast("Any", ctx.graph_provider).get_documents_paginated(
                CollectionNames.RECORDS.value,
                skip=0,
                limit=PAGE,
                filters={"orgId": org_id, "connectorId": uploads_connector_id(org_id), "connectorName": Connectors.ATTACHMENTS.value, "recordType": "FILE"},
                sort_field="_key",
                raise_on_error=True,
                after_key=after,
            )
            candidates: dict[str, dict[str, Any]] = {}
            for record in records:
                key = _key(record)
                result.processed += 1
                if key is None or int(record.get("createdAtTimestamp") or 0) >= cutoff:
                    continue
                candidates[key] = record
            if candidates:
                try:
                    use = await self._lookup(ctx)(
                        org_id, list(candidates), recorded_uploaders(candidates.items()),
                    )
                except CarriedLookupError as exc:
                    ctx.logger.warning("Janitor %s: Node did not answer for org %s (%s); nothing erased",
                                       self.name, org_id, error_text(exc))
                    result.failed = len(candidates)
                    result.cursor = {"orgs": orgs, "index": index, "after": after}
                    return result
                await self._erase_unused(ctx, org_id, candidates, use, result)
        last = _key(records[-1]) if records else None
        if len(records) == PAGE and last is not None:
            result.more = True
            result.cursor = {"orgs": orgs, "index": index, "after": last}
        elif index + 1 < len(orgs):
            result.more = True
            result.cursor = {"orgs": orgs, "index": index + 1, "after": None}
        else:
            result.cursor = {}
        return result

    async def _erase_unused(
        self, ctx: JanitorContext, org_id: str, candidates: dict[str, dict[str, Any]], use: UploadUse,
        result: BatchResult,
    ) -> None:
        kept = ctx.settings.task(self.name, default_enabled=True, default_dry_run=False).dry_run
        erase = self._eraser(ctx)
        with_chat = 0
        for key, record in candidates.items():
            gone_chat = key in use.deleted_only
            # A tracked upload no message carries is the unsent collector's.
            if not gone_chat and (key in use.carried or AWAITING_SEND_FIELD in record):
                continue
            dry_run = kept if gone_chat else ctx.dry_run
            item = f"upload:{key}"
            if ctx.attempts.blocked(item):
                result.skipped += 1
                continue
            if dry_run:
                result.deleted += 1
                continue
            try:
                await erase(org_id, key, record)
            except Exception as exc:  # one upload's failure must not stop the page
                ctx.attempts.fail(item)
                result.failed += 1
                ctx.logger.warning("Janitor %s: upload %s not erased (%s); retried later", self.name, key,
                                   type(exc).__name__)
                continue
            ctx.attempts.ok(item)
            with_chat += gone_chat
            # In a dry run ``deleted`` counts what would go, and the runner says so; what did go is logged below.
            result.deleted += not (gone_chat and ctx.dry_run)
        if with_chat:
            ctx.logger.info("Janitor %s: erased %d uploads of deleted chats of org %s", self.name, with_chat, org_id)


__all__ = [
    "CARRIED_PATH",
    "TASK_NAME",
    "CarriedLookupError",
    "ChatAbandonedUploadsTask",
    "NodeCarriedLookup",
    "UploadUse",
    "recorded_uploaders",
]
