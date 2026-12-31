"""HTTP-facing artifact gallery: display policy, listing, and metadata.

Reads only. Writes stay on ``ArtifactRegistryService``. Graph queries go
through ``IGraphDBProvider`` so this module stays store-agnostic.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from app.config.constants.arangodb import CollectionNames, RecordTypes
from app.core.org_context import org_of
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import (
    ArtifactRecord,
    ArtifactType,
    ArtifactVisibility,
    LifecycleStatus,
    deserialize_artifact_versions,
)
from app.modules.authz.chat_content_access import (
    ChatContentAccess,
    get_chat_content_access,
)
from app.modules.authz.shared_chat_files import closed_chat_files
from app.services.artifact_registry.access import ArtifactNotFoundError
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.source_access import (
    neutral_name,
    newest_open,
    withheld_versions,
)
from app.services.graph_db.common.record_visibility import is_live_record
from app.utils.user_lookup import get_caller_user

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Mapping, Sequence

__all__ = [
    "ALLOWED_GALLERY_ARTIFACT_TYPES",
    "ALLOWED_GALLERY_OWNERSHIP",
    "ALLOWED_GALLERY_SORT_FIELDS",
    "ArtifactDisplayPolicy",
    "ArtifactGalleryService",
    "ArtifactGalleryVersion",
    "ArtifactDetail",
    "ArtifactListItem",
    "ArtifactListPage",
    "ArtifactListQuery",
]

ALLOWED_GALLERY_SORT_FIELDS = frozenset(
    {"name", "createdAtTimestamp", "updatedAtTimestamp", "artifactType"}
)
ALLOWED_GALLERY_ARTIFACT_TYPES = frozenset(
    t.value for t in ArtifactType if t is not ArtifactType.TOOL_RESULT
)
ALLOWED_GALLERY_OWNERSHIP = frozenset({"all", "mine", "shared"})
# Files a listing reads from the store at a time, and how many it asks the installed chat access about at once.
_LIST_BATCH = 500
_LIST_CONCURRENCY = 8


def _enum_value(value: Any) -> str | None:
    if value is None:
        return None
    return value.value if hasattr(value, "value") else str(value)


class ArtifactDisplayPolicy:
    """Stateless user-facing visibility rules. Graph queries enforce the
    same filters; this is defense in depth for get-by-id and stream."""

    @staticmethod
    def is_user_visible(
        *,
        artifact_type: Any = None,
        is_temporary: bool | None = False,
        visibility: Any = None,
    ) -> bool:
        if _enum_value(artifact_type) == ArtifactType.TOOL_RESULT.value:
            return False
        if is_temporary is True:
            return False
        vis = _enum_value(visibility)
        if vis is not None and vis != ArtifactVisibility.VISIBLE.value:
            return False
        return True

    @classmethod
    def is_user_visible_doc(cls, artifact_doc: dict) -> bool:
        return cls.is_user_visible(
            artifact_type=artifact_doc.get("artifactType"),
            is_temporary=artifact_doc.get("isTemporary"),
            visibility=artifact_doc.get("visibility"),
        )

    @classmethod
    def is_user_visible_record(cls, record: ArtifactRecord) -> bool:
        return cls.is_user_visible(
            artifact_type=record.artifact_type,
            is_temporary=record.is_temporary,
            visibility=record.visibility,
        )


class ArtifactListQuery(BaseModel):
    search: str | None = None
    artifact_types: list[str] | None = None
    conversation_id: str | None = None
    date_from: int | None = None
    date_to: int | None = None
    sort_by: str = "createdAtTimestamp"
    sort_order: str = "desc"
    ownership: str = "all"
    page: int = 1
    limit: int = 50


class ArtifactGalleryVersion(BaseModel):
    model_config = ConfigDict(populate_by_name=True, ser_json_by_alias=True)

    version: int
    size_bytes: int = Field(default=0, serialization_alias="sizeBytes")
    content_hash: str = Field(default="", serialization_alias="contentHash")
    created_at: int = Field(default=0, serialization_alias="createdAt")


class ArtifactListItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, ser_json_by_alias=True)

    artifact_id: str = Field(serialization_alias="artifactId")
    name: str
    logical_name: str | None = Field(default=None, serialization_alias="logicalName")
    artifact_type: str = Field(serialization_alias="artifactType")
    mime_type: str | None = Field(default=None, serialization_alias="mimeType")
    size_in_bytes: int | None = Field(default=None, serialization_alias="sizeInBytes")
    version: int
    content_hash: str | None = Field(default=None, serialization_alias="contentHash")
    conversation_id: str | None = Field(default=None, serialization_alias="conversationId")
    created_at: int | None = Field(default=None, serialization_alias="createdAt")
    updated_at: int | None = Field(default=None, serialization_alias="updatedAt")
    role: str | None = None
    # Made from a record since deleted: the content is gone and the web app shows why, worded in the reader's language.
    source_removed: bool = Field(default=False, serialization_alias="sourceRemoved")


class ArtifactDetail(ArtifactListItem):
    versions: list[ArtifactGalleryVersion] = Field(default_factory=list)
    description: str = ""
    source_tool: str | None = Field(default=None, serialization_alias="sourceTool")


class ArtifactListPage(BaseModel):
    model_config = ConfigDict(populate_by_name=True, ser_json_by_alias=True)

    items: list[ArtifactListItem]
    page: int
    limit: int
    total_count: int = Field(serialization_alias="totalCount")
    total_pages: int = Field(serialization_alias="totalPages")
    counts: dict[str, int] = Field(default_factory=dict)


def _place(order: list[str], batch: list[str]) -> None:
    """Add the new ids of `batch` to `order` where the batch has them: before the next id already there, else after the
    last one, else at the end. A scan that stepped back can meet a new file before those it read."""
    known = set(order)
    new: list[str] = []
    end = len(order)
    for key in dict.fromkeys(batch):
        if key not in known:
            new.append(key)
            continue
        at = order.index(key)
        order[at:at] = new
        end = at + len(new) + 1
        new = []
    order[end:end] = new


def _owned(rows: Iterable[dict]) -> set[str]:
    """Those of `rows` that are the reader's: each carries their own edge, so it is not read again."""
    return {str(row.get("id") or "") for row in rows if (row.get("permission") or {}).get("role") == "OWNER"}


# An id that no record has, as none is made with a blank in it.
_NO_RECORD = "no record {}"


class ArtifactGalleryService:
    def __init__(self, graph: Any, chat_access: ChatContentAccess | None = None) -> None:
        self._graph = graph
        self._chat_access = chat_access

    async def list(self, actor: Actor, query: ArtifactListQuery) -> ArtifactListPage:
        user_key = await self._resolve_user_key(actor)
        sort_by = query.sort_by if query.sort_by in ALLOWED_GALLERY_SORT_FIELDS else "createdAtTimestamp"
        sort_order = "asc" if (query.sort_order or "").lower() == "asc" else "desc"
        artifact_types = self._sanitize_types(query.artifact_types)
        ownership = query.ownership if query.ownership in ALLOWED_GALLERY_OWNERSHIP else "all"
        page = max(query.page, 1)
        limit = min(max(query.limit, 1), 100)
        # A file closed to the reader is in no page and no total: with the name search a total alone would tell of it.
        # shortcut: every matching file is read for each page; ask the stores for it if one person's files run to many
        # thousands.
        opened: dict[str, ArtifactListItem] = {}
        unnamed: set[str] = set()
        met: set[str] = set()
        order: list[str] = []
        skip = 0
        while True:
            rows, _ = await self._graph.list_accessible_artifacts(
                user_id=user_key,
                org_id=actor.org_id,
                skip=skip,
                limit=_LIST_BATCH,
                search=query.search,
                artifact_types=artifact_types,
                conversation_id=query.conversation_id,
                date_from=query.date_from,
                date_to=query.date_to,
                sort_by=sort_by,
                sort_order=sort_order,
                ownership="all",
                with_counts=False,
            )
            rows = rows or []
            ids = [str(row["id"]) for row in rows]
            # Files deleted or made while the batches are read move the rest along. Each batch begins with the last row
            # of the one before; one that holds no row met before may begin too far on, so the scan steps back.
            if skip > 0 and met.isdisjoint(ids):
                skip = max(skip - _LIST_BATCH, 0)
                continue
            for item, is_named in await self._opened(
                user_key, actor, [row for row in rows if str(row["id"]) not in met],
            ):
                if not is_named:
                    if query.search:
                        # The search matched a name it is not shown under.
                        continue
                    unnamed.add(item.artifact_id)
                opened[item.artifact_id] = item
            met.update(ids)
            _place(order, ids)
            if len(rows) < _LIST_BATCH:
                break
            skip += len(rows) - 1
        listed = [opened[key] for key in order if key in opened]
        if sort_by == "name" and unnamed:
            # Its place among the others would tell of the name it is not shown under.
            named = [item for item in listed if item.artifact_id not in unnamed]
            listed = [*named, *(opened[aid] for aid in sorted(unnamed))]
        tabs = {
            "all": listed,
            "mine": [item for item in listed if item.role == "OWNER"],
            "shared": [item for item in listed if item.role != "OWNER"],
        }
        total = len(tabs[ownership])
        return ArtifactListPage(
            items=tabs[ownership][(page - 1) * limit : page * limit],
            page=page,
            limit=limit,
            total_count=total,
            total_pages=(total + limit - 1) // limit,
            counts={tab: len(items) for tab, items in tabs.items()},
        )

    async def _opened(self, user_key: str, actor: Actor, rows: list[dict]) -> list[tuple[ArtifactListItem, bool]]:
        """Those of `rows` the reader may open a version of, in order, each as of the newest one, and whether it is
        shown under its own name (`neutral_name`)."""
        rows = await self._still_open(user_key, actor, rows)
        withheld = await withheld_versions(
            self._graph, actor, [str(row.get("id") or "") for row in rows], owned=_owned(rows),
        )
        gate = asyncio.Semaphore(_LIST_CONCURRENCY)

        async def shown(row: dict) -> tuple[ArtifactListItem, bool] | None:
            closed = withheld.get(str(row.get("id") or ""), frozenset())
            async with gate:
                at = await self._newest_readable(actor, row, closed)
                if at is None:
                    return None
                is_named = 1 not in closed and (at == 1 or await self._first_granted(actor, row))
            return self._to_list_item(row, at=at, is_named=is_named), is_named

        return [item for item in await asyncio.gather(*(shown(row) for row in rows)) if item is not None]

    async def _first_granted(self, actor: Actor, row: dict) -> bool:
        return self._all_versions_granted(row) or await self._access().can_read_chat_content(
            self._graph, user_id=actor.user_id, org_id=actor.org_id, record=str(row["id"]), version=1,
        )

    async def open_among(self, actor: Actor, artifact_ids: Sequence[str]) -> list[ArtifactDetail]:
        """Those of `artifact_ids` that `get` opens, in their order; nothing is said of the rest. Each read is one statement
        about all of them, the one of what the files were made from too. A file whose chats could not all be looked through is
        left out without a word. A failed read raises."""
        ids = list(dict.fromkeys(artifact_ids))
        user_key = await self._resolve_user_key(actor)
        if not ids:
            return []
        closed: set[str] = set()
        if self._access().graph_grants_chat_content:
            closed = (await closed_chat_files(self._graph, user_key, actor.org_id, ids, ask_about_all=True)).closed
        # Asked also when no id is left, as for a missing file.
        rows = await self._graph.get_artifact_details(user_key, actor.org_id, [i for i in ids if i not in closed])
        # A person can have two edges onto one file: the first counts, as in `get`.
        held = {str(row["id"]): row for row in reversed(rows)}
        opened = await self._opened_among(actor, {artifact_id: held.get(artifact_id) for artifact_id in ids}, alike=True)
        return [opened[artifact_id] for artifact_id in ids if artifact_id in opened]

    async def get(self, actor: Actor, artifact_id: str) -> ArtifactDetail:
        user_key = await self._resolve_user_key(actor)
        row = await self._graph.get_artifact_detail(user_key, actor.org_id, artifact_id)
        row = next(iter(await self._still_open(user_key, actor, [row] if row else [], opening=True)), None)
        opened = await self._opened_among(actor, {artifact_id: row})
        if artifact_id not in opened:
            raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
        return opened[artifact_id]

    async def _opened_among(
        self, actor: Actor, asked: Mapping[str, dict | None], *, alike: bool = False,
    ) -> dict[str, ArtifactDetail]:
        """What the reader is given of these artifacts: each with its row where their own edge opens it, else None.
        ``alike``: the sources are checked by the same statements when none of them is opened."""
        gate = asyncio.Semaphore(_LIST_CONCURRENCY)

        async def one(artifact_id: str, row: dict | None) -> tuple[dict, list[int] | None] | None:
            async with gate:
                # No edge of the reader's own: only the versions chat-content access opens to them, as the file's
                # download does (`resolve_read_access`), so the two never disagree. It is asked before the file is read, as
                # whether there is a file changes nothing for a reader it opens none to.
                readable = await self._readable_versions(actor, row) if row else await self._access().readable_chat_versions(
                    self._graph, user_id=actor.user_id, org_id=actor.org_id, record=artifact_id,
                )
                if readable is not None and not readable:
                    return None
                row = row or await self._row_without_edge(actor, artifact_id)
                if not row or not ArtifactDisplayPolicy.is_user_visible_doc(row.get("artifactDoc") or {}):
                    return None
                return row, readable

        found = await asyncio.gather(*(one(artifact_id, row) for artifact_id, row in asked.items()))
        kept = {artifact_id: got for artifact_id, got in zip(asked, found, strict=True) if got is not None}
        if not kept and not alike:
            return {}
        # One more than were asked: a store may check a single id in another way than several. Only the sources of files that are
        # still open are asked about.
        none = [_NO_RECORD.format(n) for n in range(len(asked) + 1)] if alike else []
        withheld = await withheld_versions(
            self._graph, actor, [*kept, *none], owned=_owned(row for row, _ in kept.values()), beside=none,
        )
        opened: dict[str, ArtifactDetail] = {}
        for artifact_id, (row, readable) in kept.items():
            given = readable
            if (closed := withheld.get(artifact_id)) is not None:
                every = range(1, int(row.get("version") or 1) + 1)
                given = [v for v in (every if readable is None else readable) if v not in closed]
            if given is None or given:
                opened[artifact_id] = self._to_detail(row, given)
        return opened

    async def list_versions(self, actor: Actor, artifact_id: str) -> list[ArtifactGalleryVersion]:
        detail = await self.get(actor, artifact_id)
        return detail.versions

    async def _still_open(self, user_key: str, actor: Actor, rows: list[dict], *, opening: bool = False) -> list[dict]:
        """`rows` without the files of chats the reader can no longer open. A file whose chats could not all be checked
        is left out of a list, and is an error for the caller `opening` it."""
        others = [str(row.get("id") or "") for row in rows if (row.get("permission") or {}).get("role") != "OWNER"]
        if not others or not self._access().graph_grants_chat_content:
            return rows
        closed, undecided = await closed_chat_files(self._graph, user_key, actor.org_id, others)
        if opening and undecided:
            raise PermissionVerificationUnavailableError()
        return [row for row in rows if str(row.get("id") or "") not in closed]

    def _access(self) -> ChatContentAccess:
        return self._chat_access or get_chat_content_access()

    async def _row_without_edge(self, actor: Actor, artifact_id: str) -> dict | None:
        """The artifact as `get_artifact_detail` returns it, for a reader with no permission edge on it: None when it
        is not a live artifact of the reader's org. It names no permission, so it grants nothing by itself."""
        record = await self._graph.get_document(artifact_id, CollectionNames.RECORDS.value)
        if (
            not record
            or org_of(record) != actor.org_id
            or record.get("recordType") != RecordTypes.ARTIFACT.value
            or not is_live_record(record)
        ):
            return None
        art = await self._graph.get_document(artifact_id, CollectionNames.ARTIFACTS.value) or {}
        return {
            "id": record.get("id") or record.get("_key") or artifact_id,
            "recordName": record.get("recordName"),
            "recordType": record.get("recordType"),
            "mimeType": record.get("mimeType"),
            "sizeInBytes": record.get("sizeInBytes"),
            "version": record.get("version"),
            "createdAtTimestamp": record.get("createdAtTimestamp"),
            "updatedAtTimestamp": record.get("updatedAtTimestamp"),
            "artifactDoc": {
                key: art.get(key)
                for key in (
                    "name", "artifactType", "conversationId", "visibility", "mimeType", "sizeInBytes", "logicalName",
                    "contentHash", "versions", "description", "sourceTool", "isTemporary",
                )
            },
            "permission": None,
        }

    def _all_versions_granted(self, row: dict) -> bool:
        """Whether the reader's own edge on the row opens every version: their OWNER
        edge, or any edge where graph edges grant chat content. Anyone else (a direct
        share, where they do not) opens what the installed access lets them."""
        role = (row.get("permission") or {}).get("role")
        return role == "OWNER" or self._access().graph_grants_chat_content

    async def _readable_versions(self, actor: Actor, row: dict) -> list[int] | None:
        """The versions of the row's artifact the reader may open, oldest first;
        None when they may open every one."""
        if self._all_versions_granted(row):
            return None
        record_id = str(row.get("id") or "")
        if not record_id:
            return []
        return await self._access().readable_chat_versions(
            self._graph, user_id=actor.user_id, org_id=actor.org_id, record=record_id,
        )

    async def _newest_readable(self, actor: Actor, row: dict, withheld: Container[int] = frozenset()) -> int | None:
        """The version a listing shows the reader: the current one when they may open
        it, else the newest they may open; None when they may open none. `withheld`:
        those they may not be given for what they were made from."""
        current = int(row.get("version") or 1)
        if self._all_versions_granted(row):
            return newest_open(range(1, current + 1), withheld)
        record_id = str(row.get("id") or "")
        if not record_id:
            return None
        if current not in withheld and await self._access().can_read_chat_content(
            self._graph, user_id=actor.user_id, org_id=actor.org_id, record=record_id, version=current,
        ):
            return current
        readable = await self._readable_versions(actor, row)
        return newest_open(readable or (), withheld)

    async def _resolve_user_key(self, actor: Actor) -> str:
        user = await get_caller_user(self._graph, actor.user_id, org_id=actor.org_id)
        if not user:
            raise ArtifactNotFoundError("User not found")
        user_key = user.get("_key") or user.get("id")
        if not user_key:
            raise ArtifactNotFoundError("User not found")
        return user_key

    @staticmethod
    def _sanitize_types(artifact_types: list[str] | None) -> list[str] | None:
        if artifact_types is None:
            return None
        return [t for t in artifact_types if t in ALLOWED_GALLERY_ARTIFACT_TYPES]

    @staticmethod
    def _versions_from_doc(
        artifact_doc: dict, current_version: int, created_at: int | None = None,
    ) -> list[ArtifactGalleryVersion]:
        """The versions the bookkeeping records; an artifact never bumped has none, and its one version is
        described by the artifact itself, written when its record was (`created_at`)."""
        raw = deserialize_artifact_versions(artifact_doc.get("versions"))
        versions: list[ArtifactGalleryVersion] = []
        for entry in raw:
            registry_version = entry.get("registryVersion")
            if registry_version is None:
                continue
            versions.append(
                ArtifactGalleryVersion(
                    version=int(registry_version),
                    size_bytes=int(entry.get("sizeBytes") or 0),
                    content_hash=str(entry.get("contentHash") or ""),
                    created_at=int(entry.get("createdAt") or 0),
                )
            )
        if not versions:
            versions.append(
                ArtifactGalleryVersion(
                    version=current_version or 1,
                    size_bytes=int(artifact_doc.get("sizeInBytes") or 0),
                    content_hash=str(artifact_doc.get("contentHash") or ""),
                    created_at=int(created_at or 0),
                )
            )
        versions.sort(key=lambda v: v.version)
        return versions

    @classmethod
    def _to_list_item(
        cls, row: dict, *, at: int | None = None, pinned: bool = False, is_named: bool = True,
    ) -> ArtifactListItem:
        """The row as a listing shows it; `at` an older version than the current one
        describes the file as of that version, for a reader who may open no later one.
        `pinned` describes `at` from its own version entry even when it is the current one. Not `is_named`: the reader
        may not open the first version, which the name was written with."""
        art = row.get("artifactDoc") or {}
        current = int(row.get("version") or 1)
        item = ArtifactListItem(
            artifact_id=str(row.get("id") or ""),
            name=art.get("name") or row.get("recordName") or "",
            logical_name=art.get("logicalName"),
            artifact_type=art.get("artifactType") or "OTHER",
            mime_type=art.get("mimeType") or row.get("mimeType"),
            size_in_bytes=art.get("sizeInBytes") if art.get("sizeInBytes") is not None else row.get("sizeInBytes"),
            version=current,
            content_hash=art.get("contentHash"),
            conversation_id=art.get("conversationId"),
            created_at=row.get("createdAtTimestamp"),
            updated_at=row.get("updatedAtTimestamp"),
            role=(row.get("permission") or {}).get("role"),
            source_removed=art.get("lifecycleStatus") == LifecycleStatus.SOURCE_REMOVED.value,
        )
        entries = deserialize_artifact_versions(art.get("versions"))
        if at is None or (at == current and not (pinned and entries)):
            return item if is_named else cls._unnamed(item)
        shown = next(
            (v for v in cls._versions_from_doc(art, current, row.get("createdAtTimestamp")) if v.version == at), None,
        )
        entry = next((e for e in entries if e.get("registryVersion") == at), {})
        item = item.model_copy(update={
            "version": at,
            "mime_type": entry.get("mimeType") or item.mime_type,
            "size_in_bytes": shown.size_bytes if shown else None,
            "content_hash": (shown.content_hash or None) if shown else None,
            "updated_at": (shown.created_at or row.get("createdAtTimestamp")) if shown else row.get("createdAtTimestamp"),
        })
        return item if is_named else cls._unnamed(item)

    @staticmethod
    def _unnamed(item: ArtifactListItem) -> ArtifactListItem:
        name = neutral_name(item.mime_type)
        return item.model_copy(update={"name": name, "logical_name": name})

    @classmethod
    def _to_detail(cls, row: dict, readable: list[int] | None = None) -> ArtifactDetail:
        """The row with its versions; `readable` (None: every one) the versions the
        reader may open, the newest of which the detail describes."""
        art = row.get("artifactDoc") or {}
        current = int(row.get("version") or 1)
        # The record and the artifact may be read apart, so the artifact's own fields can already be a newer version's
        # than the record's: a reader limited to some versions gets the newest one's entry, never those fields.
        has_first = readable is None or 1 in readable
        item = cls._to_list_item(
            row, at=readable[-1] if readable else None, pinned=readable is not None, is_named=has_first,
        )
        versions = cls._versions_from_doc(art, current, row.get("createdAtTimestamp"))
        if readable is not None:
            allowed = set(readable)
            versions = [v for v in versions if v.version in allowed]
        return ArtifactDetail(
            **item.model_dump(),
            versions=versions,
            # Written with the first version, so it goes with it.
            description=(art.get("description") or "") if has_first else "",
            source_tool=art.get("sourceTool"),
        )
