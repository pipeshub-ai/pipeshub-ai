"""Store one uploaded session in its own folder of its owner's private collection, through the knowledge-base push.

The push gives what an upload needs: a fixed record per external id, no write for content that is already stored, and the
role check on the collection. An upload is the whole session, so sending it again, or after a crash, is harmless.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.localKB.push.contract import PushRefusal

from .render import REVISIONS

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
    from app.connectors.sources.localKB.push.service import KbPushService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    from .render import Document, Place

logger = logging.getLogger(__name__)

COLLECTION_NAME = "Claude Code sessions"
SUBAGENTS_FOLDER = "Subagents"
#: Named by the org and then the person, and erased with the org (``org_purge.org_keyed_directories``).
SESSIONS_DIRECTORY = "/services/codingSessions/"
_CONFLICT = 409
_TRIES = 6
_create_locks: dict[tuple[str, str], asyncio.Lock] = {}


def collection_key(org_id: str, user_id: str) -> str:
    return f"{SESSIONS_DIRECTORY}{org_id}/{user_id}"


@dataclass
class Stored:
    counts: Counter[str] = field(default_factory=Counter)
    record_id: str | None = None  # the summary's
    deleted: bool = False


async def _usable(graph: IGraphDBProvider, kb_id: str) -> bool:
    kb = await graph.get_document(kb_id, CollectionNames.APPS.value, raise_on_error=True)
    return bool(kb) and not kb.get("isDeleted")


async def private_collection(
    config: ConfigurationService, graph: IGraphDBProvider, kb_service: KnowledgeBaseService, org_id: str, user_id: str,
) -> str:
    """The id of the person's own collection for sessions, made on first use and again if they deleted it.

    Nobody else can open it until its owner shares it, as with any collection. Uploads go on after that.
    """
    key = collection_key(org_id, user_id)
    async with _create_locks.setdefault((org_id, user_id), asyncio.Lock()):
        saved = await config.get_config(key, use_cache=False, raise_on_error=True)
        kb_id = saved.get("kbId") if isinstance(saved, dict) else None
        if kb_id and await _usable(graph, kb_id):
            return kb_id
        made = await kb_service.create_knowledge_base(user_id=user_id, org_id=org_id, name=COLLECTION_NAME)
        if not made or made.get("success") is False:
            code = (made or {}).get("code")
            raise PushRefusal(code if code in (404, 503) else 500, "COLLECTION_NOT_CREATED", "Your sessions collection could not be created.")
        if await config.compare_and_set_config(key, saved, {"kbId": made["id"]}):
            return made["id"]
        # Another process made one first: use that, and do not leave a second, empty collection behind.
        await kb_service.delete_knowledge_base(made["id"], user_id, org_id)
        saved = await config.get_config(key, use_cache=False, raise_on_error=True)
        if not isinstance(saved, dict) or not saved.get("kbId"):
            raise PushRefusal(503, "COLLECTION_NOT_CREATED", "Your sessions collection could not be created; retry.", extra={"retryAfter": 5})
        return saved["kbId"]


class _Deleted(Exception):
    """The person deleted this folder, and with it what it held."""


@dataclass
class _Folders:
    """The folders of one session, remembered by id: a delete leaves nothing behind, so only this tells "deleted" from "new"."""

    config: ConfigurationService
    graph: IGraphDBProvider
    kb_service: KnowledgeBaseService
    kb_id: str
    org_id: str
    user_id: str
    key: str
    saved: dict[str, Any] | None = None

    async def load(self) -> None:
        self.saved = await self.config.get_config(self.key, use_cache=False, raise_on_error=True)

    async def _save(self, slot: str, entry: dict[str, Any]) -> bool:
        # A collection made again after a delete starts afresh.
        same = self.saved if isinstance(self.saved, dict) and self.saved.get("kbId") == self.kb_id else {"kbId": self.kb_id, "folders": {}}
        new = {**same, "folders": {**same["folders"], slot: entry}}
        if not await self.config.compare_and_set_config(self.key, self.saved, new):
            return False
        self.saved = new
        return True

    def _entry(self, slot: str) -> dict[str, Any] | None:
        return self.saved["folders"].get(slot) if isinstance(self.saved, dict) and self.saved.get("kbId") == self.kb_id else None

    async def get(self, slot: str, name: str, unique: str = "", parent: str | None = None, at: int | None = None) -> str:
        """The folder's id, made on first use. With ``at``, the name follows ``name`` until the person renames the folder."""
        entry = self._entry(slot)
        if entry is None:
            return await self._make(slot, name, unique, parent, at or 0)
        folder = await self.graph.get_document(entry["id"], CollectionNames.RECORDS.value, raise_on_error=True)
        if not folder or folder.get("isDeleted") or folder.get("connectorId") != self.kb_id:
            raise _Deleted
        if at is not None and at >= entry["at"] and name != entry["wanted"] and folder.get("recordName") == entry["name"]:
            await self._rename(slot, entry, name, unique, at)
        return entry["id"]

    async def _make(self, slot: str, name: str, unique: str, parent: str | None, at: int) -> str:
        for candidate in dict.fromkeys((name, name + unique)):
            if parent:
                made = await self.kb_service.create_nested_folder(self.kb_id, parent, candidate, self.user_id, self.org_id)
            else:
                made = await self.kb_service.create_folder_in_kb(self.kb_id, candidate, self.user_id, self.org_id)
            made = made or {}
            if made.get("success") or made.get("code") != _CONFLICT:
                break
        folder_id = made.get("id")
        if not folder_id and made.get("code") == _CONFLICT:
            # Ours, from an upload that stopped before it could save the id.
            found = await self.graph.find_folder_by_name_in_parent(self.kb_id, candidate, parent, raise_on_error=True)
            folder_id = (found or {}).get("id") or (found or {}).get("_key")
        if not folder_id:
            raise PushRefusal(503, "FOLDER_NOT_CREATED", "The session's folder could not be created; retry.", extra={"retryAfter": 5})
        for _ in range(_TRIES):
            if await self._save(slot, {"id": folder_id, "name": candidate, "wanted": name, "at": at}):
                return folder_id
            # Another upload of this session saved first: another folder's id, or this one's.
            await self.load()
            if isinstance(self.saved, dict) and self.saved.get("kbId") != self.kb_id:
                break  # the collection was deleted and made again meanwhile: the retry goes to the new one
            saved = self._entry(slot)
            if saved:
                # It may have found the folder made here by its name, and saved that.
                if made.get("success") and saved["id"] != folder_id:
                    await self.kb_service.delete_folder(self.kb_id, folder_id, self.user_id)
                return saved["id"]
        # The folder stays: the retry finds it by its name.
        raise PushRefusal(503, "FOLDER_NOT_CREATED", "This session is being uploaded twice; retry.", extra={"retryAfter": 5})

    async def _rename(self, slot: str, entry: dict[str, Any], name: str, unique: str, at: int) -> None:
        for candidate in dict.fromkeys((name, name + unique)):
            done = await self.kb_service.updateFolder(entry["id"], self.kb_id, self.user_id, candidate)
            if done and done.get("success"):
                await self._save(slot, {"id": entry["id"], "name": candidate, "wanted": name, "at": at})
                return
            if (done or {}).get("code") != _CONFLICT:
                break
        logger.warning("coding_session.folder_not_renamed code=%s", (done or {}).get("code"))  # the old name still works


async def session_folder(
    config: ConfigurationService, graph: IGraphDBProvider, kb_service: KnowledgeBaseService, place: Place,
    *, kb_id: str, org_id: str, user_id: str,
) -> str | None:
    """The id of the folder these documents go in, or None when the person deleted it."""
    folders = _Folders(config, graph, kb_service, kb_id, org_id, user_id, f"{collection_key(org_id, user_id)}/{place.session_id}")
    await folders.load()
    unique = f" ({place.session_id[:8]})"
    try:
        if place.agent_id is None:
            return await folders.get("session", place.folder, unique, at=place.at)
        session = await folders.get("session", place.session_folder, unique)
        group = await folders.get("subagents", SUBAGENTS_FOLDER, parent=session)
        return await folders.get(f"agent:{place.agent_id}", place.folder, f" ({place.agent_id[:20]})", group, place.at)
    except _Deleted:
        return None


async def _push(push: KbPushService, doc: Document, kb_id: str, folder_id: str, org_id: str, user_id: str) -> tuple[str, str | None]:
    envelope: dict[str, Any] = doc.envelope
    renamed = False
    for left in reversed(range(_TRIES)):
        try:
            done = await push.push(kb_id=kb_id, user_id=user_id, org_id=org_id, body=json.dumps(envelope).encode(), folder_id=folder_id)
        except PushRefusal as r:
            if r.reason in ("RECORD_IN_TRASH", "FOLDER_NOT_FOUND", "FOLDER_IN_TRASH"):
                return "deleted", None  # the folder check passed, so these were deleted just now
            if r.reason == "STALE_VERSION" and r.extra["currentVersion"] // REVISIONS > doc.envelope["version"] // REVISIONS:
                return "unchanged", None  # an older upload that arrived late
            if not left:
                raise
            if r.reason == "DUPLICATE_NAME" and not renamed:
                renamed = True
                tail = hashlib.sha256(doc.external_id.encode()).hexdigest()[:6]
                envelope = {**envelope, "recordName": f"{doc.envelope['recordName']} ({tail})"}
            elif r.reason == "STALE_VERSION":
                # The same last message, stored with a later revision: the same content is unchanged there, other content a conflict.
                envelope = {**envelope, "version": r.extra["currentVersion"]}
            elif r.reason == "VERSION_CONFLICT":
                # A new title, a file edited since, or a newer parser changes a record without a new message.
                envelope = {**envelope, "version": r.extra["currentVersion"] + 1}
            else:
                raise
        else:
            return done.status, done.record_id
    raise AssertionError("unreachable")


async def store_documents(push: KbPushService, docs: list[Document], *, kb_id: str, folder_id: str, org_id: str, user_id: str) -> Stored:
    """Push the documents in order, the summary first, into the session's folder."""
    out = Stored()
    for i, doc in enumerate(docs):
        status, record_id = await _push(push, doc, kb_id, folder_id, org_id, user_id)
        out.counts[status] += 1
        if i == 0:
            out.record_id = record_id
        if status == "deleted":
            out.deleted = True
            break
    return out
