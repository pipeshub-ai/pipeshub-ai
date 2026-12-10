import asyncio
import base64
import json
import re
import uuid
import weakref
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Literal, Optional, Union

from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    AppGroups,
    CollectionNames,
    ConnectorScopes,
    Connectors,
    DeleteSource,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.service import DefaultEndpoints, config_node_constants
from app.connectors.core.base.data_processor.storage_cleanup import StorageCleanupHelper
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    ensure_written,
)
from app.connectors.sources.localKB.api.models import GrantablePermissionRole
from app.connectors.services.entity_cleanup_intents import (
    EntityCleanupIntentError,
    record_pending_entity_cleanup,
)
from app.connectors.services.kafka_service import KafkaService
from app.connectors.services.late_write_sweep import (
    LateWriteSweepIntentError,
    record_pending_late_write_sweep,
)
from app.connectors.services.storage_release import (
    StorageReleaseIntentError,
    record_pending_storage_release,
    release_connector_storage,
)
from app.connectors.services.trash_purge import load_purge_settings
from app.connectors.services.paid_results_cleanup import (
    connector_record_ids,
    purge_paid_results,
    purge_paid_results_of_gone,
)
from app.connectors.services.conversation_redaction_intents import (
    record_redaction_intent,
    settle_after_delete,
)
from app.connectors.services.vector_cleanup_events import (
    STORED_DOCUMENTS_REASON_UPLOAD_ABANDONED,
    build_connector_cleanup_events,
    build_gone_connector_cleanup_events,
    build_stored_document_cleanup_events,
    log_cleanup_publish_failure,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import RestoreRefused
from app.core.db.errors import CommitOutcomeUnknown
from app.core.org_context import bound_org_id, current_org_id
from app.connectors.sources.localKB.handlers.delete_lease import hold_delete_lease
from app.connectors.sources.localKB.push.contract import is_pushed_revision
from app.connectors.sources.localKB.upload_grant import GrantedDocument
from app.agents.knowledge_cleanup import drop_from_agent_knowledge
from app.harness.knowledge.service import KnowledgePublications, container_id
from app.models.entities import FileRecord, RecordType, SourcePerson
from app.models.source_dates import (
    UPLOAD_SOURCE_CREATED_FIELD,
    SourceTimestampOrigin,
    epoch_ms,
    parse_origin,
    upload_origin,
)
from app.modules.indexing.record_republish import reembeds_from_storage
from app.modules.retrieval.selection_scope import CONNECTION_OUTSIDE_MESSAGE
from app.services.cache.invalidation_hooks import notify_kb_records_changed, notify_principals_changed
from app.services.featureflag.platform_settings import is_soft_delete_enabled
from app.services.graph_db.common.cascade_retry import CASCADE_ATTEMPTS
from app.services.graph_db.common.cascade_retry import backoff as cascade_backoff
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.graph_db.common.record_visibility import RecordVisibility, is_live_record
from app.services.graph_db.common.utils import KB_MAX_FOLDER_DEPTH, RESTORED_AT_FIELD, STRAND_REPUBLISH_FIELD
from app.services.storage_documents import KB_UPLOADS_PREFIX, StorageDocuments, StorageUploadError
from app.services.messaging.lanes.lifecycle import (
    assign_lane_to_new_connector,
    free_lane_of_deleted_connector,
)
from app.services.graph_db.interface.graph_db_provider import (
    IGraphDBProvider,
    MoveDestinationMissing,
)
from app.utils import error_class
from app.utils.retry import retry_async
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_lookup import get_caller_user
from app.utils.user_messages import DATABASE_UNREACHABLE, PEOPLE_GONE, action_failed, folder_in_trash, not_found

if TYPE_CHECKING:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import TransactionStore

read_collections = [
    collection.value for collection in CollectionNames
]

write_collections = [
    collection.value for collection in CollectionNames
]

MONGO_USER_GRAPH_KEY_LOOKUP_CHUNK_SIZE = 500

# The event loop holds tasks only weakly, and the service is built per request,
# so background cleanups are kept alive here until they finish.
_BACKGROUND_TASKS: set[asyncio.Task] = set()

# Restore asks for the role its delete needed: an owner or a writer.
#: ``(kb_id, live ids, delete-batch members)`` to the ids a connected app may not reach.
ConnectionCheck = Callable[[str, list[str], list[dict]], Awaitable[set[str]]]

RESTORE_FILE_ROLES = ("OWNER", "WRITER")
RESTORE_BATCH_ROLES = ("OWNER", "WRITER")
MAX_RESTORE_RECORD_IDS = 100
MAX_ABANDONED_UPLOAD_IDS = 500
# "name (restored)", "name (restored 2)", ... before giving up on a free name.
MAX_RESTORED_NAME_ATTEMPTS = 50
RESTORE_TURNED_OFF_REASON = (
    "Restoring deleted items is turned off in this workspace. Ask an admin to turn on "
    "\"Move Deleted Records to the Trash\" in Labs, then try again."
)
TRASH_TURNED_OFF_REASON = (
    "The trash is turned off in this workspace. Ask an admin to turn on "
    "\"Move Deleted Records to the Trash\" in Labs, then try again."
)
TRASH_NEEDS_EDIT_ACCESS_REASON = (
    "You need edit access to this collection to see and restore its deleted items. "
    "Ask the collection's owner for edit access."
)
DEFAULT_TRASH_PAGE_SIZE = 25
MAX_TRASH_PAGE_SIZE = 100
# A listing's total counts this many items at most and says so (``totalCapped``), as the knowledge hub's does: past it, "10,000+".
TOTAL_CAP = 10_000
# The trash list counts this many delete batches at most, and page numbers reach no further; nextCursor goes on.
TRASH_TOTAL_CAP = TOTAL_CAP
MAX_TRASH_CURSOR_LENGTH = 1024
PAGE_BEYOND_LIMIT = "PAGE_BEYOND_LIMIT"
TRASH_PAGE_BEYOND_LIMIT_REASON = (
    f"Page numbers reach the first {TRASH_TOTAL_CAP:,} deleted items. "
    "To go further, ask for the next page with the nextCursor of the page before it."
)
TRASH_CURSOR_REFUSED_REASON = (
    "This cursor is not one this list gave you, or your access to the collection changed. "
    "Start again from the first page."
)
RESTORE_CHANGED_REASON = (
    "This item changed while it was being restored, so nothing was restored. "
    "Refresh the page and try again."
)
FOLDER_DEPTH_LIMIT_REASON = (
    f"Folders can be nested at most {KB_MAX_FOLDER_DEPTH} levels deep. "
    "Move this content higher up, or flatten some of the folders."
)
UPLOAD_PATH_SEGMENT_REASON = (
    'An upload path cannot have a folder named ".", ".." or only whitespace, or an empty '
    "segment: each would create a folder with that literal name. Remove those segments "
    "from the path and retry."
)
# Same wording as the gateway's FOLDER_NAME_DOT_MESSAGE, so both layers refuse alike.
FOLDER_NAME_DOT_REASON = 'Folder names cannot be ".", ".." or only whitespace.'
MOVE_INTO_ACTION = "move items into it"

KB_BEING_DELETED_REASON = "This knowledge base is being deleted, so it can't be changed."
# A request with no organization bound reads no user at all: the same answer the routes give for a missing orgId.
NO_ORG_REASON = "userId and orgId are required"


def _no_org() -> dict:
    return {"success": False, "code": 400, "reason": NO_ORG_REASON}


OWNER_USER_ID_HIDDEN_ONLY_REASON = (
    "ownerUserId is only valid when creating a hidden knowledge base"
)
HIDDEN_GRANTS_ONLY_REASON = (
    "Initial member grants are only valid when creating a hidden knowledge base"
)
KB_CREATED_SHARING_UNFINISHED_REASON = (
    "The knowledge base was created, but sharing it with everyone could not be finished. "
    "Share it again instead of creating it again."
)
KB_NEW_MEMBERS_ADDED_ROLES_UNSAVED_REASON = (
    "The new people were added, but the role change for people already in this knowledge base "
    "could not be saved. Change their role again."
)


def _hidden_kb_follows_project_membership(kb_doc: dict | None) -> bool:
    """A project's linked file collection is `isHidden`. Its membership must
    follow the project, so the person who first opened it is not an immovable
    creator the way they are on a normal Collection."""
    return bool(kb_doc) and kb_doc.get("isHidden") is True


def _is_hidden_orphan_initiator(kb_doc: dict | None, user_id: str) -> bool:
    return (
        _hidden_kb_follows_project_membership(kb_doc)
        and str(kb_doc.get("initiatedBy") or "") == str(user_id)
    )


def _user_kb_permission_edge(
    *,
    from_id: str,
    kb_id: str,
    role: str,
    timestamp: int,
) -> dict[str, object]:
    return {
        "from_id": from_id,
        "from_collection": CollectionNames.USERS.value,
        "to_id": kb_id,
        "to_collection": CollectionNames.APPS.value,
        "externalPermissionId": "",
        "type": "USER",
        "role": role,
        "createdAtTimestamp": timestamp,
        "updatedAtTimestamp": timestamp,
        "lastUpdatedTimestampAtSource": timestamp,
    }


# Every public coroutine of KnowledgeBaseService, by what DELETING means for it. A "write" must
# refuse a KB being deleted (409); a new method fails the classification test until it is listed.
KB_METHOD_CLASS: dict[str, Literal["write", "read", "exempt"]] = {
    "update_knowledge_base": "write",
    "create_folder_in_kb": "write",
    "create_nested_folder": "write",
    "updateFolder": "write",
    "delete_folder": "write",
    "update_record": "write",
    "delete_records_in_kb": "write",
    "delete_records_in_folder": "write",
    "restore_record": "write",
    "restore_records": "write",
    "create_kb_permissions": "write",
    "update_kb_permission": "write",
    "remove_kb_permission": "write",
    "upload_records_to_kb": "write",
    "upload_records_to_folder": "write",
    "validate_folder_for_upload": "write",
    "move_record": "write",
    "get_knowledge_base": "read",
    "list_user_knowledge_bases": "read",
    "list_trash": "read",
    "list_kb_permissions": "read",
    "get_kb_children": "read",
    "get_folder_children": "read",
    "create_knowledge_base": "exempt",
    "delete_knowledge_base": "exempt",
    "finish_delete": "exempt",
    "delete_unchecked": "exempt",
    "abandon_uploads": "exempt",
}

_KEEP_STATUS = object()


def folder_levels_in_path(file_path: str) -> int:
    """Folder levels a relative upload path adds: 'a/b/c.txt' -> 2."""
    parts = [part for part in (file_path or "").split("/") if part]
    return max(len(parts) - 1, 0)


def is_dot_folder_name(name: str) -> bool:
    """Whether a folder name is really a path component: "." or ".." once trimmed.

    The gateway refuses these (and blank names) for folder create and rename; this
    is the same rule for callers that reach the connector directly. Any other name
    with dots (".env", "..keep", "...", "a.b") is a real name.
    """
    return name.strip() in (".", "..")


def upload_path_has_invalid_segment(file_path: str) -> bool:
    """Whether a relative upload path has a segment that would mint a bogus folder.

    Each "/"-joined segment of an upload path becomes a folder (the last becomes
    the file), and those folder names are stored as sent. So a folder segment
    that is ".", ".." or blank once trimmed (the gateway refuses the same names
    for folder create and rename), or an empty segment anywhere ("a//b.txt",
    "/a.txt", "a/"), would create a real folder with that literal name. The
    file segment is held to "."/".." and empty only: the file's own name comes
    from the record, not the path. Names like "..txt", ".env" or "..." are left
    alone. An empty path (a file uploaded to the root) has no folder segments
    and is fine.
    """
    if not file_path:
        return False
    *folders, leaf = file_path.split("/")
    if any(not folder.strip() or is_dot_folder_name(folder) for folder in folders):
        return True
    return leaf.strip() in ("", ".", "..")


def restored_name(name: str, attempt: int, *, is_file: bool) -> str:
    """The name a restored item takes when its own is taken: ``report (restored).pdf``.

    A file keeps its extension last, so its type still reads from the name.
    """
    label = "restored" if attempt <= 1 else f"restored {attempt}"
    stem, dot, extension = name.rpartition(".")
    if is_file and dot and stem:
        return f"{stem} ({label}).{extension}"
    return f"{name} ({label})"


def _mutation_succeeded(result: object) -> bool:
    """Did a graph-provider permission mutation actually succeed?

    The providers disagree on the return contract: arango's
    `remove_kb_permission` returns a bare bool, every other path returns a dict
    carrying `success`. A failure dict is still truthy, so a plain
    `if result:` reported provider failures to the caller as success.
    """
    if isinstance(result, dict):
        return bool(result.get("success"))
    return bool(result)


def _after_write(refusal: dict | None, landed_reason: str) -> dict | None:
    """A refusal from a step after a write landed: a 503 says nothing was done and invites a retry, so it is a 500."""
    if (refusal or {}).get("code") == 503:
        return {"success": False, "code": 500, "reason": landed_reason}
    return refusal


def _store_unavailable() -> dict:
    """The store could not answer just now: ``kb_router`` sends it as a 503 with ``Retry-After``."""
    return {"success": False, "code": 503, "reason": DATABASE_UNREACHABLE}


def _failed(error: Exception, reason: str) -> dict:
    """A method's catch-all answer: the store's 503 for a failure it could not answer just now
    (``error_class.retry_later``), else a 500 with ``reason``. A commit whose outcome is unknown stays 500, as in
    ``request_log``: the write may have landed, and a retried create makes a second knowledge base. A dict, not a
    raise: ``_after_write`` and ``restore_records`` read the answer of a method they call."""
    if error_class.retry_later(error) and not error_class.chain_or_members_have(error, CommitOutcomeUnknown):
        return _store_unavailable()
    return {"success": False, "code": 500, "reason": reason}


def _deleted() -> dict:
    return {
        "success": True,
        "reason": "Knowledge base and all contents deleted successfully",
        "code": 200,
    }


def _people_gone() -> dict:
    return {
        "success": False,
        "reason": PEOPLE_GONE,
        "code": 400,
    }


_CLIENT_ERROR_MIN = 400
_SERVER_ERROR_MIN = 500


def _provider_refusal_code(result: object) -> Optional[int]:
    """The status a graph provider chose when it refused a request on purpose.

    The providers *return* their failures instead of raising, so a caller's
    ``except`` never sees them. A failure they wrote themselves — the container is
    gone, the requester is not an owner — carries a 4xx ``code`` (neo4j spells it
    as a string); a failure that is really ``str(e)`` carries 500 or no code at
    all. That is the only reliable line between wording meant for a reader and
    exception text, so classifying on the words themselves is not safe.
    """
    if not isinstance(result, dict):
        return None
    try:
        code = int(result["code"])
    except (KeyError, TypeError, ValueError):
        return None
    return code if _CLIENT_ERROR_MIN <= code < _SERVER_ERROR_MIN else None


def _children_pagination(page: int, limit: int, total: int) -> dict:
    """The pagination of a collection's or a folder's listing: the total and the pages stop at ``TOTAL_CAP`` (``totalCapped``); whether a next page exists is the exact answer."""
    shown = min(total, TOTAL_CAP)
    pages = (shown + limit - 1) // limit
    return {"page": page, "limit": limit, "totalItems": shown, "totalPages": pages, "hasNext": page * limit < total, "hasPrev": page > 1, "totalCapped": total > TOTAL_CAP}


def _browse_failure(result: object, missing: str, action: str) -> dict:
    """Turn a failed provider browse into something a person can act on."""
    if _provider_refusal_code(result) == 404:
        return {"success": False, "code": 404, "reason": missing}
    return {"success": False, "code": 500, "reason": action_failed(action)}


# What a user chooses about their own upload. Everything else on the record (keys, ids, org, connector,
# storage document, paths, URLs, type, origin, revision, delete state, access rule, uploader) comes from the
# signed grant (key, document, MIME type, extension) or is computed by the server; any other key in the body
# is ignored. These fields only describe the user's own file, so they are normalised, never a reason to refuse
# an upload: only a name that is empty once cleaned makes a file unusable.
MAX_UPLOAD_NAME = 255  # the length the API allows for a KB or folder name (api/models.py)
_MAX_UPLOAD_SIZE = 1 << 42
_MAX_UPLOAD_TIME = 1 << 53
_UPLOAD_EXTENSION = re.compile(r"[A-Za-z0-9_+-]{1,32}")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class UnusableUploadError(ValueError):
    """The file has no usable name."""


def _clean_upload_name(record_dict: dict, file_dict: dict) -> str:
    name = file_dict.get("name") if file_dict.get("name") is not None else record_dict.get("recordName")
    if not isinstance(name, str):
        raise UnusableUploadError("file has no name")
    name = _CONTROL_CHARS.sub("", name).strip()[:MAX_UPLOAD_NAME].strip()
    if not name:
        raise UnusableUploadError("file name is empty")
    return name


def _upload_extension(granted_extension: str) -> Optional[str]:
    """The extension the gateway computed from the file name (it sends the name without it), cleaned: no leading
    dot, lower-case, and none if outside the safe pattern. The body's own extension is never used."""
    extension = granted_extension.lstrip(".").lower()
    return extension if _UPLOAD_EXTENSION.fullmatch(extension) else None


def _upload_time(value: Any, default: int) -> int:  # noqa: ANN401
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not 0 <= value <= _MAX_UPLOAD_TIME:
        return default
    return int(value)


def checked_upload_fields(record_dict: dict, file_dict: dict, now: int) -> dict[str, Any]:
    """The only fields of an uploaded file taken from the body (name, size, times), normalised. Raises
    UnusableUploadError for a file with no usable name; nothing else is a reason to refuse."""
    name = _clean_upload_name(record_dict, file_dict)
    size = record_dict.get("sizeInBytes", file_dict.get("sizeInBytes"))
    return {
        "name": name,
        "size": size if type(size) is int and 0 <= size <= _MAX_UPLOAD_SIZE else None,
        "source_created": _upload_time(record_dict.get("sourceCreatedAtTimestamp"), now),
        "source_modified": _upload_time(record_dict.get("sourceLastModifiedTimestamp"), now),
    }


# The duplicate-name check reads the parent's names, then the write lands several
# awaits later, so two uploads of one name at the same moment both pass the check.
# Neither graph backend has a uniqueness constraint over (parent, name, type), so
# uploads to one KB are serialised here. This covers one process only: replicas of
# the connectors service can still race.
_UPLOAD_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def _upload_lock(kb_id: str) -> asyncio.Lock:
    lock = _UPLOAD_LOCKS.get(kb_id)
    if lock is None:
        lock = asyncio.Lock()
        _UPLOAD_LOCKS[kb_id] = lock
    return lock


def _ambient_org() -> str | None:
    """The org of the request this runs in, so a KB change moves that org's viewer-scope version and not every org's."""
    try:
        return current_org_id()
    except Exception:  # no org bound (a job): the caller's global bump is the safe answer
        return None



# No signature: a trash cursor names only a position (the delete time and batch id of the last
# item on a page the caller was shown), and every page is read again with the caller's own role
# filter, so an edited cursor can move where a page starts, never widen what it may hold. It is
# bound to the collection and to the listing kind (single files only, or every batch) so that a
# cursor from another list is refused rather than read as a position in this one.
def _trash_cursor(kb_id: str, deleted_at: int, batch_id: str, *, files_only: bool) -> str:
    raw = json.dumps({"kb": kb_id, "f": files_only, "t": deleted_at, "b": batch_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _trash_cursor_position(cursor: str, kb_id: str, *, files_only: bool) -> tuple[int, str] | None:
    """The ``(batchDeletedAt, batchId)`` a cursor of this listing names, or None for any other string."""
    try:
        wire = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except ValueError:  # bad base64, non-ASCII, bad UTF-8 and bad JSON are all ValueErrors
        return None
    if not isinstance(wire, dict) or wire.get("kb") != kb_id or wire.get("f") is not files_only:
        return None
    deleted_at, batch_id = wire.get("t"), wire.get("b")
    if isinstance(deleted_at, bool) or not isinstance(deleted_at, int) or not isinstance(batch_id, str) or not batch_id:
        return None
    # What a store cannot bind (past int64, a NUL in text) would fail the read as a 500.
    if not 0 <= deleted_at < 2**63 or "\x00" in batch_id:
        return None
    return deleted_at, batch_id


class KnowledgeBaseService:
    """Data handler for knowledge base operations."""

    def __init__(
        self,
        logger,
        graph_provider: IGraphDBProvider,
        kafka_service : KafkaService,
        processor_for_kb: Callable[[str], Awaitable["DataSourceEntitiesProcessor"]] = None,
        config_service=None,
    ) -> None:
        self.logger = logger
        self.graph_provider = graph_provider
        self.kafka_service = kafka_service
        self.graph_data_store = GraphDataStore(logger, graph_provider)
        # Returns the processor of the KB's own connector instance, so KB records go
        # through the same graph-write + Kafka path, and the same org, as connectors.
        self.processor_for_kb = processor_for_kb
        # Needed to resolve the storage endpoint for upload signed-url routes.
        self.config_service = config_service

    async def _read_or_refusal[T](self, read: Awaitable[T]) -> tuple[T | None, dict | None]:
        """(``read``'s answer, None); (None, a 503 refusal) when the graph store could not answer it.

        The refusal is what ``get_document_or_503`` answers, as a dict: ``kb_router`` sends a 503 with ``Retry-After``.
        Pass a read made with ``raise_on_error=True``; without it a failed read is None, which reads as absent.
        """
        try:
            return await read, None
        except Exception as e:
            # Logged here: the exception stops here, so no cause reaches the request log. A driver's text can quote what was sent.
            error_class.log_failure(self.logger, "kb.store_read.failed", e, include_error_text=False)
            return None, _store_unavailable()

    def _mutation_failure(self, result: object, action: str) -> dict:
        """Turn a failed graph-provider write into something a person can act on.

        Passes on only what the provider refused on purpose (its 4xx cases, which
        it worded for a reader); anything else is ``str(e)`` and is logged here
        instead of being handed to the caller.
        """
        code = _provider_refusal_code(result)
        if code is not None and isinstance(result, dict) and result.get("reason"):
            return {"success": False, "code": code, "reason": result["reason"]}
        # The provider's own text can carry driver detail: the log names the action and the code only.
        self.logger.error("❌ Graph provider could not %s (code %s)", action, result.get("code") if isinstance(result, dict) else None)
        return {"success": False, "code": 500, "reason": action_failed(action)}

    async def _destination_folder_refusal(
        self, kb_id: str, folder_id: str, action: str, missing_reason: str
    ) -> dict:
        """The answer for a destination folder that is not a live folder of this KB.

        A folder in the trash gets a 409 that says so and how to get past it; one
        that is not there at all keeps its 404. *action* completes "you can't …".
        """
        if not await self.graph_provider.validate_folder_in_kb(
            kb_id, folder_id, visibility=RecordVisibility.DELETED
        ):
            return {"success": False, "code": 404, "reason": missing_reason}
        try:
            folder = await self.graph_provider.get_document(folder_id, CollectionNames.RECORDS.value)
        except Exception as e:
            self.logger.warning("Could not read the name of folder %s in the trash: %s", folder_id, e)
            folder = None
        return {
            "success": False,
            "code": 409,
            "reason": folder_in_trash((folder or {}).get("recordName"), action),
        }

    async def _exceeds_folder_depth(self, parent_folder_id: Optional[str], added_levels: int) -> bool:
        """Would adding *added_levels* folder levels under *parent_folder_id*
        (None = collection root) go past KB_MAX_FOLDER_DEPTH?"""
        if added_levels <= 0:
            return False
        base = await self.graph_provider.get_folder_depth(parent_folder_id) if parent_folder_id else 0
        return base + added_levels > KB_MAX_FOLDER_DEPTH

    def _validation_failure(self, result: object, action: str) -> dict:
        """Same rule as ``_mutation_failure``, for the checks routers read as ``valid``."""
        failure = self._mutation_failure(result, action)
        failure["valid"] = False
        return failure

    async def _resolve_user_and_kb_access(
        self,
        kb_id: str,
        user_id: str,
        required_roles: Optional[List[str]] = None,
        permission_denied_reason: Optional[str] = None,
        *,
        for_write: bool = False,
        org_id: str | None = None,
    ) -> tuple[Optional[str], Optional[str], Optional[Dict]]:
        """
        Resolve user + KB access in one place, minimising DB round-trips.

        Returns (user_key, user_role, error_dict).
        On success error_dict is None.
        On failure user_key and user_role are None and error_dict carries the
        structured response (success=False, code, reason).

        Authz outcome:
        - User has a role that satisfies required_roles → success.
        - User has a role but below required_roles → 403 (insufficient permission).
        - User has NO role on the KB → 404. Existence is hidden from callers with no
          relationship to the KB to prevent cross-tenant id enumeration (we do not
          distinguish "forbidden" from "not found" for them).

        Args:
            required_roles: roles that grant access (None = any role).
            permission_denied_reason: custom message when the user's role is
                insufficient (overrides the generic message).
            for_write: refuse (409) a KB that is being deleted. Checked after the role, so
                a caller with no access cannot learn that the KB is being deleted.
            org_id: the request's org when the caller has it; else the bound one. With neither, no user is read.
        """
        org_id = org_id or bound_org_id()
        if not org_id:
            return None, None, _no_org()
        user, refusal = await self._read_or_refusal(
            get_caller_user(self.graph_provider, user_id, raise_on_error=True, org_id=org_id)
        )
        if refusal:
            return None, None, refusal
        if not user:
            self.logger.warning(f"⚠️ User not found: {user_id}")
            return None, None, {
                "success": False,
                "code": 404,
                "reason": (
                    "We couldn't find your account in this workspace. Sign out and sign back in; "
                    "if that doesn't help, ask a workspace admin to check your access."
                ),
            }

        user_key = user.get("id") or user.get("_key")
        if not user_key:
            self.logger.error(
                f"❌ User record for {user_id} has no 'id' or '_key' field — "
                f"keys present: {list(user.keys())}"
            )
            return None, None, {"success": False, "code": 500, "reason": action_failed("check your access")}

        # Check permission first — if the user has any role, the KB must exist
        # (see invariant assumption in the docstring above).
        # The request's org (a job binds none and gets no role): never the org of a team or collection
        user_role = await self.graph_provider.get_user_kb_permission(kb_id, user_key, org_id=org_id or _ambient_org())

        if not user_role:
            # No permission edge at all → 404 (do NOT reveal whether the KB exists;
            # this prevents cross-tenant id enumeration). A user who HAS a role but
            # below required_roles gets a 403 below — that only leaks KB existence to
            # legitimate members, which is fine.
            self.logger.warning(f"⚠️ User {user_key} has no access to KB {kb_id}")
            return None, None, {"success": False, "code": 404, "reason": "Knowledge base not found"}

        if required_roles and user_role not in required_roles:
            reason = permission_denied_reason or (
                "You do not have permission to perform this action on this knowledge base"
            )
            self.logger.warning(
                f"⚠️ User {user_key} role '{user_role}' insufficient for KB {kb_id} "
                f"(required: {', '.join(required_roles)})"
            )
            return None, None, {"success": False, "code": 403, "reason": reason}

        if for_write:
            refusal = await self._refuse_if_deleting(kb_id)
            if refusal:
                return None, None, refusal

        return user_key, user_role, None

    async def _refuse_if_deleting(self, kb_id: str) -> dict | None:
        """409 when the KB is being deleted. A failed read raises: an unknown state is not "live"."""
        kb = await self.graph_provider.get_document(kb_id, CollectionNames.APPS.value, raise_on_error=True)
        if kb is not None and kb.get("status") == APP_STATUS_DELETING:
            return {"success": False, "code": 409, "reason": KB_BEING_DELETED_REASON, "errorCode": "KB_BEING_DELETED"}
        return None

    async def _resolve_user_ids_to_graph_keys(
        self,
        user_ids: List[str],
        requester_id: str,
    ) -> tuple[Optional[List[str]], Optional[Dict]]:
        """Resolve Mongo userIds to graph user _keys for KB permission graph ops."""
        if not user_ids:
            return [], None
        if not bound_org_id():
            return None, _no_org()
        requester = await self.graph_provider.get_user_by_user_id(user_id=requester_id, org_id=bound_org_id())
        org_id = requester.get("orgId") if requester else None
        try:
            mapping = await self.graph_provider.get_graph_user_keys_by_mongo_user_ids(
                user_ids,
                org_id,
                chunk_size=MONGO_USER_GRAPH_KEY_LOOKUP_CHUNK_SIZE,
            )
            missing = [uid for uid in user_ids if uid not in (mapping or {})]
            if missing:
                self.logger.warning(f"Share refused: users {missing} not found in org {org_id}")
                return None, _people_gone()
            return [mapping[uid] for uid in user_ids], None
        except ValueError as e:
            # The providers raise this, naming the missing ids, when any user is unknown.
            self.logger.warning(
                f"Share refused for requester {requester_id} in org {org_id}: {e}"
            )
            return None, _people_gone()

    async def _teams_not_in_requester_org(
        self,
        team_ids: list[str],
        requester_id: str,
    ) -> Optional[dict]:
        """Error dict unless every team exists in the requester's org."""
        if not team_ids:
            return None
        if not bound_org_id():
            return _no_org()
        requester = await self.graph_provider.get_user_by_user_id(user_id=requester_id, org_id=bound_org_id())
        org_id = requester.get("orgId") if requester else None
        teams = await self.graph_provider.get_nodes_by_field_in(
            CollectionNames.TEAMS.value, "id", team_ids, ["id", "orgId"]
        )
        in_org = {t.get("id") for t in teams or [] if org_id and t.get("orgId") == org_id}
        # Another org's team reads as missing, so team ids can't be probed across tenants.
        missing = [team_id for team_id in team_ids if team_id not in in_org]
        if missing:
            self.logger.warning(f"Share refused: teams {missing} are not in org {org_id}")
            return {
                "success": False,
                "reason": (
                    "One or more of the selected teams no longer exists or isn't part of your "
                    "organization. Refresh the page and choose the teams again."
                ),
                "code": 404,
            }
        return None

    async def _assert_no_folder_sibling_conflict(
        self,
        kb_id: str,
        parent_folder_id: Optional[str],
        folder_name: str,
        exclude_record_id: str,
    ) -> Optional[Dict]:
        """
        Check for folder name conflicts with siblings in the same parent.
        
        Returns error dict with 409 if conflict exists, None if no conflict.
        """
        existing_folder = await self.graph_provider.find_folder_by_name_in_parent(
            kb_id=kb_id,
            folder_name=folder_name,
            parent_folder_id=parent_folder_id,
            exclude_folder_id=exclude_record_id,
        )
        
        if existing_folder:
            location = "this folder" if parent_folder_id else "collection root"
            return {
                "success": False,
                "code": 409,
                "reason": f"Folder '{folder_name}' already exists in {location}",
            }
        return None

    @staticmethod
    def _file_mime_type(record_doc: dict, file_doc: dict) -> str:
        """The file's type, matching what the duplicate-name queries compare against.

        The processor stores it on the record only; older file nodes also carry it.
        """
        mime_type = record_doc.get("mimeType")
        return mime_type if mime_type is not None else file_doc.get("mimeType", "")

    async def _assert_no_file_sibling_conflict(
        self,
        kb_id: str,
        parent_folder_id: Optional[str],
        file_name: str,
        mime_type: str,
        exclude_record_id: str,
    ) -> Optional[Dict]:
        """
        Check for file name conflicts with siblings in the same parent.
        
        Returns error dict with 409 if conflict exists, None if no conflict.
        """
        existing_file = await self.graph_provider.find_file_by_name_in_parent(
            kb_id=kb_id,
            file_name=file_name,
            mime_type=mime_type,
            parent_folder_id=parent_folder_id,
            exclude_record_id=exclude_record_id,
        )
        
        if existing_file:
            location = "this folder" if parent_folder_id else "this location"
            return {
                "success": False,
                "code": 409,
                "reason": f"A file named '{file_name}' already exists in {location}",
            }
        return None

    async def create_knowledge_base(
        self,
        user_id: str,
        org_id: str,
        name: str,
        is_hidden: bool = False,
        owner_user_id: str | None = None,
        writer_user_ids: list[str] | None = None,
        reader_user_ids: list[str] | None = None,
        team_ids: list[str] | None = None,
    ) -> Optional[Dict]:
        """Create a new knowledge base.

        is_hidden excludes the KB from list/browse/unscoped-search surfaces
        (e.g. a project's linked file collection) while it remains fully
        resolvable when explicitly referenced by id (filters.kb, direct get).

        owner_user_id (hidden KBs only) is who becomes createdBy/OWNER — the
        project owner, not whoever triggered first use. The authenticated
        caller, if different, is granted WRITER in the same write so they can
        upload immediately without becoming an immovable creator.
        """
        try:
            self.logger.info(f"🚀 Creating KB '{name}' for user {user_id} in org {org_id}")

            if not name or not name.strip():
                return {"success": False, "code": 400, "reason": "Knowledge base name is required"}
            name = name.strip()

            extra_writers = list(writer_user_ids or [])
            extra_readers = list(reader_user_ids or [])
            extra_teams = list(team_ids or [])
            if (owner_user_id or extra_writers or extra_readers or extra_teams) and not is_hidden:
                reason = (
                    OWNER_USER_ID_HIDDEN_ONLY_REASON
                    if owner_user_id
                    else HIDDEN_GRANTS_ONLY_REASON
                )
                return {"success": False, "code": 400, "reason": reason}

            # Step 1: Look up user
            user, refusal = await self._read_or_refusal(
                get_caller_user(self.graph_provider, user_id, raise_on_error=True, org_id=org_id)
            )
            if refusal:
                return refusal
            if not user:
                self.logger.warning(f"⚠️ User not found: {user_id}")
                return {
                    "success": False,
                    "code": 404,
                    "reason": f"User not found for user_id: {user_id}"
                }

            requester_key = user.get('id') or user.get('_key')
            user_name = user.get('fullName') or f"{user.get('firstName', '')} {user.get('lastName', '')}".strip() or 'Unknown'
            self.logger.info(f"✅ Found user: {user_name} (key: {requester_key})")

            created_by = user_id
            owner_key = requester_key
            if owner_user_id and owner_user_id != user_id:
                owner = await self.graph_provider.get_user_by_user_id(user_id=owner_user_id, org_id=org_id)
                if not owner:
                    self.logger.warning(f"⚠️ Owner not found in org {org_id}: {owner_user_id}")
                    return {
                        "success": False,
                        "code": 404,
                        "reason": f"User not found for user_id: {owner_user_id}",
                    }
                # Same-org check goes through the existing grant resolver so
                # this file does not grow another direct orgId payload read.
                _, owner_err = await self._resolve_user_ids_to_graph_keys(
                    [owner_user_id], user_id,
                )
                if owner_err:
                    self.logger.warning(f"⚠️ Owner not found in org {org_id}: {owner_user_id}")
                    return {
                        "success": False,
                        "code": 404,
                        "reason": f"User not found for user_id: {owner_user_id}",
                    }
                created_by = owner_user_id
                owner_key = owner.get("id") or owner.get("_key")

            # The requester already has WRITER (or OWNER) from the create
            # write. A direct-viewer who is an editor via a team still
            # arrives in extra_readers from the project member row — sharing
            # that would demote them and block the upload they just started.
            already_granted = {user_id, created_by}
            extra_writers = [uid for uid in extra_writers if uid not in already_granted]
            extra_readers = [uid for uid in extra_readers if uid not in already_granted]

            if extra_writers or extra_readers or extra_teams:
                grant_error = await self._validate_hidden_member_grants(
                    created_by, extra_writers, extra_readers, extra_teams,
                )
                if grant_error:
                    return grant_error

            timestamp = get_epoch_timestamp_in_ms()
            kb_key = str(uuid.uuid4())

            self.logger.info(f"📋 Generated KB ID: {kb_key}")

            kb_data = {
                "id": kb_key,
                # External user id (not the graph user_key) — matches every
                # other connector type's createdBy convention, which
                # connector_registry._can_access_connector compares against.
                "createdBy": created_by,
                "orgId": org_id,
                "name": name,
                "type": Connectors.KNOWLEDGE_BASE.value,
                "appGroup": AppGroups.LOCAL_STORAGE.value,
                "authType": "NONE",
                "scope": ConnectorScopes.PERSONAL.value,
                "isActive": True,
                "isAgentActive": True,
                "isConfigured": True,
                "isAuthenticated": True,
                "vectorMembershipBackfilled": True,
                "hideConnector": True,  # Excluded from main connector management UI
                "isHidden": is_hidden,
                "createdAtTimestamp": timestamp,
                "updatedAtTimestamp": timestamp,
            }
            if is_hidden:
                kb_data["initiatedBy"] = user_id

            permission_edges = [
                _user_kb_permission_edge(
                    from_id=owner_key,
                    kb_id=kb_key,
                    role="OWNER",
                    timestamp=timestamp,
                )
            ]
            if requester_key != owner_key:
                permission_edges.append(
                    _user_kb_permission_edge(
                        from_id=requester_key,
                        kb_id=kb_key,
                        role="WRITER",
                        timestamp=timestamp,
                    )
                )

            # ORG_APP_RELATION is validated against basic_edge_schema in Arango
            # (additionalProperties: False — only _from/_to/createdAtTimestamp
            # allowed), so no entityType/updatedAtTimestamp here.
            org_app_edge = {
                "from_id": org_id,
                "from_collection": CollectionNames.ORGS.value,
                "to_id": kb_key,
                "to_collection": CollectionNames.APPS.value,
                "createdAtTimestamp": timestamp,
            }

            # USER_APP_RELATION is validated against user_app_relation_schema
            # in Arango, which requires syncState/lastSyncUpdate — same
            # convention as every other connector's user-app edge.
            user_app_edge = {
                "from_id": owner_key,
                "from_collection": CollectionNames.USERS.value,
                "to_id": kb_key,
                "to_collection": CollectionNames.APPS.value,
                "syncState": "NOT_STARTED",
                "lastSyncUpdate": timestamp,
                "createdAtTimestamp": timestamp,
                "updatedAtTimestamp": timestamp,
            }

            async def write_kb(tx_store: "TransactionStore") -> None:
                ensure_written(
                    await tx_store.batch_upsert_nodes([kb_data], CollectionNames.APPS.value), "the knowledge base",
                )
                ensure_written(
                    await tx_store.batch_create_edges(permission_edges, CollectionNames.PERMISSION.value),
                    "the knowledge base owner's permission",
                )
                ensure_written(
                    await tx_store.batch_create_edges([org_app_edge], CollectionNames.ORG_APP_RELATION.value),
                    "the knowledge base's link to the organization",
                )
                ensure_written(
                    await tx_store.batch_create_edges([user_app_edge], CollectionNames.USER_APP_RELATION.value),
                    "the knowledge base's link to its owner",
                )

            # Creates by one user collide on that user's node (a Neo4j deadlock,
            # an ArangoDB write conflict). explicit: a failure leaves no half-made
            # KB on Neo4j either. Every write is keyed by kb_key, so a re-run after
            # a partial auto-commit (NEO4J_CREATE_TRANSACTIONS=false) lands the
            # same KB once.
            self.logger.info("💾 Executing database operations...")
            try:
                await self.graph_data_store.execute_idempotent_in_transaction(write_kb, explicit=True)
            finally:
                await notify_principals_changed(org_id)  # the owner's grant is new; also after a partial auto-commit
            # After the commit, and outside the retry: the lane is keyed by
            # kb_key, so a second call returns the same lane. Best-effort; a
            # failure is logged and the first publish places the KB instead.
            await assign_lane_to_new_connector(
                self.logger,
                kb_key,
                connector_type=Connectors.KNOWLEDGE_BASE.value,
                scope=ConnectorScopes.PERSONAL.value,
                org_id=org_id,
            )

            share_error = await self._share_hidden_kb_as_owner(
                kb_key,
                created_by,
                extra_writers,
                extra_readers,
                extra_teams,
            )
            if share_error:
                # A retry would write a second knowledge base: each create makes a new kb_key.
                return _after_write(share_error, KB_CREATED_SHARING_UNFINISHED_REASON)

            caller_role = "OWNER" if requester_key == owner_key else "WRITER"
            self.logger.info(f"✅ KB '{name}' created successfully: {kb_key}")
            return {
                "id": kb_data["id"],
                "name": kb_data["name"],
                "createdAtTimestamp": kb_data["createdAtTimestamp"],
                "updatedAtTimestamp": kb_data["updatedAtTimestamp"],
                "success": True,
                "userRole": caller_role,
            }

        except Exception as e:
            self.logger.error(f"❌ KB creation failed for '{name}': {str(e)}")
            return _failed(e, action_failed("create this knowledge base"))

    async def _validate_hidden_member_grants(
        self,
        owner_user_id: str,
        writer_user_ids: list[str],
        reader_user_ids: list[str],
        team_ids: list[str],
    ) -> dict | None:
        """Refuse create before the write when a grant principal is gone."""
        grant_users = list(dict.fromkeys([*writer_user_ids, *reader_user_ids]))
        if grant_users:
            _, resolve_err = await self._resolve_user_ids_to_graph_keys(
                grant_users, owner_user_id,
            )
            if resolve_err:
                return resolve_err
        return await self._teams_not_in_requester_org(team_ids, owner_user_id)

    async def _share_hidden_kb_as_owner(
        self,
        kb_id: str,
        owner_user_id: str,
        writer_user_ids: list[str],
        reader_user_ids: list[str],
        team_ids: list[str],
    ) -> dict | None:
        """Grant the rest of a project's members after create, acting as the
        owner so an editor's JWT is not required to share the new collection."""
        if writer_user_ids:
            result = await self.create_kb_permissions(
                kb_id, owner_user_id, writer_user_ids, [], "WRITER",
            )
            if not (result or {}).get("success"):
                return result
        if reader_user_ids:
            result = await self.create_kb_permissions(
                kb_id, owner_user_id, reader_user_ids, [], "READER",
            )
            if not (result or {}).get("success"):
                return result
        if team_ids:
            result = await self.create_kb_permissions(
                kb_id, owner_user_id, [], team_ids, "",
            )
            if not (result or {}).get("success"):
                return result
        return None

    async def get_knowledge_base(
        self,
        kb_id: str,
        user_id: str,
    ) -> Optional[Dict]:
        """Get Knowledge base details"""
        try:
            self.logger.info(f"Getting knowledge base {kb_id} for user {user_id}")

            user_key, user_role, err = await self._resolve_user_and_kb_access(kb_id, user_id)
            if err:
                return err

            result = await self.graph_provider.get_knowledge_base(
                kb_id=kb_id,
                user_id=user_key,
            )

            if result:
                self.logger.info(f"Knowledge base retrieved successfully: {result}")
                return result
            else:
                self.logger.warning("Knowledge base not found after permission check")
                return {"success": False, "reason": "Knowledge base not found", "code": 404}

        except Exception as e:
            self.logger.error(f"❌ Failed to get knowledge base: {str(e)}")
            return _failed(e, action_failed("open this knowledge base"))

    async def list_user_knowledge_bases(
        self,
        user_id: str,
        org_id: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        permissions: Optional[List[str]] = None,
        sort_by: str = "name",
        sort_order: str = "asc",
    ) -> Union[List[Dict],Dict]:
        """List knowledge bases with pagination and filtering"""
        try:
            self.logger.info(f" Listing knowledge bases for user {user_id}")

            self.logger.info(f"Looking up user by user_id: {user_id}")
            user, refusal = await self._read_or_refusal(
                get_caller_user(self.graph_provider, user_id, raise_on_error=True, org_id=org_id)
            )
            if refusal:
                return refusal
            if not user:
                self.logger.warning(f"⚠️ User not found for user_id: {user_id}")
                return {
                    "success": False,
                    "code": 404,
                    "reason": f"User not found for user_id: {user_id}"
                }
            user_key = user.get('id') or user.get('_key')

            # Calculate pagination
            skip = (page - 1) * limit

            # Validate sort parameters
            valid_sort_fields = ["name", "updatedAtTimestamp", "updatedAtTimestamp", "userRole"]
            if sort_by not in valid_sort_fields:
                sort_by = "name"
            if sort_order.lower() not in ["asc", "desc"]:
                sort_order = "asc"

            kbs, total_count, available_filters = await self.graph_provider.list_user_knowledge_bases(
                user_id=user_key,
                org_id=org_id,
                skip=skip,
                limit=limit,
                search=search,
                permissions=permissions,
                sort_by=sort_by,
                sort_order=sort_order,
            )

            if isinstance(kbs, dict) and kbs.get("success") is False:
                return kbs

            # Calculate pagination metadata
            total_pages = (total_count + limit - 1) // limit

            # Build applied filters
            applied_filters = {}
            if search:
                applied_filters["search"] = search
            if permissions:
                applied_filters["permissions"] = permissions
            if sort_by != "name":
                applied_filters["sort_by"] = sort_by
            if sort_order != "asc":
                applied_filters["sort_order"] = sort_order

            result = {
                "knowledgeBases": kbs,
                "pagination": {
                    "page": page,
                    "limit": limit,
                    "totalCount": total_count,
                    "totalPages": total_pages,
                    "hasNext": page < total_pages,
                    "hasPrev": page > 1
                },
                "filters": {
                    "applied": applied_filters,
                    "available": available_filters
                }
            }


            self.logger.info(f"✅ Found {len(kbs)} knowledge bases (page {page}/{total_pages})")
            return result

        except Exception as e:
            self.logger.error(f"❌ Failed to list knowledge bases: {str(e)}")
            return _failed(e, action_failed("load your knowledge bases"))

    async def update_knowledge_base(
        self,
        kb_id: str,
        user_id: str,
        updates: Dict,
    ) -> Optional[Dict]:
        """Update knowledge base details"""
        try:
            self.logger.info(f"🚀 Updating knowledge base {kb_id}")
            timestamp = get_epoch_timestamp_in_ms()
            user_key, user_role, err = await self._resolve_user_and_kb_access(
                kb_id, user_id,
                required_roles=["OWNER", "WRITER"],
                for_write=True,
            )
            if err:
                return err
            if "name" in updates:
                if not updates["name"] or not str(updates["name"]).strip():
                    return {"success": False, "code": 400, "reason": "Knowledge base name cannot be empty"}
                updates["name"] = str(updates["name"]).strip()
            updates["updatedAtTimestamp"] = timestamp
            # Update in database. A push or a delete writes the same KB document, and the store aborts
            # one of two concurrent writers: write again instead of failing the rename.
            result = None
            for attempt in range(CASCADE_ATTEMPTS):
                try:
                    result = await self.graph_provider.update_knowledge_base(
                        kb_id=kb_id,
                        updates=updates
                    )
                    break
                except Exception as e:
                    if attempt + 1 >= CASCADE_ATTEMPTS or not self.graph_provider.is_write_conflict(e):
                        raise
                    await cascade_backoff(attempt)

            if result:
                self.logger.info("✅ Knowledge base updated successfully")
                return {
                    "success":True,
                    "reason":"Knowledge base updated successfully",
                    "code":200
                }
            else:
                self.logger.warning("⚠️ Failed to update knowledge base")
                return {
                    "success":False,
                    "reason":"Knowledge base not found",
                    "code":404
                }

        except Exception as e:
            self.logger.error(f"❌ Failed to update knowledge base: {str(e)}")
            return _failed(e, action_failed("update this knowledge base"))

    async def _writer_may_delete_hidden_orphan(self, kb_id: str, user_id: str) -> bool:
        """The editor who created a project collection may remove their empty
        unused copy after losing the link race. Any WRITER delete would let
        another editor drop the project's live collection."""
        kb = await self.graph_provider.get_document(kb_id, CollectionNames.APPS.value)
        if not _is_hidden_orphan_initiator(kb, user_id):
            return False
        try:
            files = await self.graph_provider.get_uploaded_document_ids(kb_id)
        except Exception:
            return False
        return not files

    async def delete_knowledge_base(
        self,
        kb_id: str,
        user_id: str,
        org_id: str,
    ) -> Optional[Dict]:
        """Delete a knowledge base.

        A KB is an ``apps`` doc whose records carry ``connectorId == kb_id``, so we
        reuse the generic ``delete_connector_instance`` cascade (dynamic edge sweep —
        removes inheritPermissions and any future edge types, with empty
        recordGroups/roles/groups sets a no-op for a KB) and emit a single
        ``bulkDeleteRecords`` event for Qdrant vector cleanup, matching connector delete.
        """
        try:
            self.logger.info(f"🚀 Deleting knowledge base {kb_id}")
            user_key, user_role, err = await self._resolve_user_and_kb_access(
                kb_id, user_id, required_roles=["OWNER", "WRITER"],
                permission_denied_reason="Only KB owners can delete knowledge bases", org_id=org_id,
            )
            if err:
                # _resolve_user_and_kb_access already logged the denial at warning level;
                # re-logging here at error would inflate error-rate metrics with auth events.
                return err
            if user_role != "OWNER" and not await self._writer_may_delete_hidden_orphan(
                kb_id, user_id,
            ):
                return {
                    "success": False,
                    "code": 403,
                    "reason": "Only KB owners can delete knowledge bases",
                }

            self.logger.info(f"🔐 User {user_key} has {user_role} permission - proceeding with deletion")

            result = await self.delete_unchecked(kb_id, org_id)
            if result.get("success"):
                self.logger.info(f"✅ Knowledge base {kb_id} deleted successfully by user_key={user_key}")
            return result

        except Exception as e:
            self.logger.error(f"❌ Failed to delete knowledge base {kb_id}: {str(e)}")
            self.logger.error(f"❌ Error type: {type(e).__name__}")

            # Only log full traceback for unexpected errors
            if not isinstance(e, (ValueError, KeyError, PermissionError)):
                import traceback
                self.logger.error(f"❌ Traceback: {traceback.format_exc()}")

            return _failed(e, action_failed("delete this knowledge base"))

    async def delete_unchecked(self, kb_id: str, org_id: str) -> dict:
        """Delete a knowledge base with no check of who asks: the caller decided (the owner path above, or the purge
        of a removed user deleting what only they could reach). Same result shape as ``delete_knowledge_base``; may
        raise."""
        # Recorded before anything is removed: a lost deleteConnectorEntities
        # is then still reconciled by the indexing service, and an unfinished
        # storage release and what indexing writes after the delete by the
        # connectors service.
        try:
            await record_pending_entity_cleanup(
                self.config_service, org_id=org_id, connector_id=kb_id,
                connector_name=Connectors.KNOWLEDGE_BASE.value,
            )
            await record_pending_storage_release(
                self.config_service, org_id=org_id, connector_id=kb_id,
            )
            await record_pending_late_write_sweep(
                self.config_service, self.graph_provider, org_id=org_id, connector_id=kb_id,
            )
        except (EntityCleanupIntentError, StorageReleaseIntentError, LateWriteSweepIntentError) as e:
            self.logger.error("❌ Could not record the cleanup owed by KB %s; not deleting it", kb_id)
            return _failed(e, action_failed("delete this knowledge base"))
        self.logger.info("Storage release intent recorded | org=%s connector=%s", org_id, kb_id)

        # Committed before the cascade collects anything: a push that commits
        # after this sees the marker and refuses; one that committed before it
        # is collected. A failure before the cascade starts puts the status back.
        previous = await self._mark_deleting(kb_id)
        if previous is None:
            return {"success": False, "code": 404, "reason": "Knowledge base not found"}
        restore = _KEEP_STATUS if previous[0] == APP_STATUS_DELETING else previous[0]

        result = await self._run_delete(kb_id, org_id, restore_status=restore)
        if result.get("success"):
            self._start_storage_cleanup(org_id, kb_id)
        return result

    async def finish_delete(self, org_id: str, kb_id: str) -> dict:
        """Run the rest of a delete the owner started: the cascade and its cleanup events.

        For the storage-release finisher, when the owner can no longer retry (the cascade
        removed the owner's permission edge before it failed). Every step is idempotent, so
        it is safe next to an owner's retry. The storage release is left to the finisher's
        next pass. Never raises.
        """
        try:
            kb = await self.graph_provider.get_document(kb_id, CollectionNames.APPS.value, raise_on_error=True)
            if kb is None:
                return {"success": True, "code": 200, "reason": "Knowledge base already deleted"}
            if kb.get("status") != APP_STATUS_DELETING:
                return {"success": False, "code": 409, "reason": "Knowledge base is not being deleted"}
            return await self._run_delete(kb_id, org_id, restore_status=_KEEP_STATUS)
        except Exception as e:
            self.logger.error("❌ Could not finish the delete of knowledge base %s: %s", kb_id, e)
            return _failed(e, action_failed("delete this knowledge base"))

    async def _mark_deleting(self, kb_id: str) -> tuple[str | None] | None:
        """Commit ``apps.status = DELETING``. ``(previous status,)``, or None when the KB is gone.

        Two deleters (an owner's retry next to another, or the finisher) write the same field, and one
        of them is told it lost a write-write conflict. It reads the KB again: the rival's marker is
        then as good as its own, and a status that is still not DELETING is written once more.
        """
        for attempt in range(CASCADE_ATTEMPTS):
            kb = await self.graph_provider.get_document(kb_id, CollectionNames.APPS.value, raise_on_error=True)
            if kb is None:
                return None
            previous = kb.get("status")
            if previous == APP_STATUS_DELETING:
                return (previous,)
            try:
                if not await self.graph_provider.update_knowledge_base(
                    kb_id=kb_id, updates={"status": APP_STATUS_DELETING}
                ):
                    return None
            except Exception as e:
                if attempt + 1 >= CASCADE_ATTEMPTS or not self.graph_provider.is_write_conflict(e):
                    raise
                await cascade_backoff(attempt)
                continue
            return (previous,)
        raise RuntimeError(f"could not mark knowledge base {kb_id} as being deleted")

    async def _restore_status(self, kb_id: str, status: Optional[str]) -> None:
        try:
            await self.graph_provider.update_knowledge_base(kb_id=kb_id, updates={"status": status})
        except Exception as e:
            self.logger.error("❌ Could not put back the status of knowledge base %s: %s", kb_id, e)

    async def _run_delete(self, kb_id: str, org_id: str, *, restore_status: object) -> dict:
        async with hold_delete_lease(self.config_service, kb_id, f"kb-delete:{uuid.uuid4().hex}", self.logger):
            # A failed delete leaves the intent: a concurrent delete of this KB
            # may have committed and still owe its release, and the reconciler
            # drops the intent once stale if the KB does still exist.
            try:
                refused = await self._schedule_upload_removal(kb_id, org_id=org_id)
            except Exception:
                if restore_status is not _KEEP_STATUS:
                    await self._restore_status(kb_id, restore_status)
                raise
            if refused:
                if restore_status is not _KEEP_STATUS:
                    await self._restore_status(kb_id, restore_status)
                return refused
            try:
                paid_result_record_ids = await connector_record_ids(
                    self.graph_provider, self.config_service, self.logger, org_id, kb_id, raise_on_error=True,
                )
                # Before the graph rows go: nothing can list the records after.
                redaction_keys = await record_redaction_intent(
                    self.config_service, org_id=org_id, connector_id=kb_id, record_ids=paid_result_record_ids,
                )
            except Exception:
                if restore_status is not _KEEP_STATUS:
                    await self._restore_status(kb_id, restore_status)
                raise

            # From here the cascade may have removed part of the KB, so the status stays DELETING.
            try:
                result = await self.graph_provider.delete_connector_instance(
                    connector_id=kb_id, org_id=org_id
                )
            finally:
                # Whether or not it finished, the cascade may have removed the members' access: the collections'
                # epoch moves too, so no reader check stored before it is used after it.
                await notify_principals_changed(org_id)
                await notify_kb_records_changed(kb_id, org_id)
            # Whatever the outcome: only the records the graph no longer holds are redacted.
            await settle_after_delete(self.config_service, self.graph_provider, self.logger, redaction_keys)

            if result and result.get("success"):
                # Vector cleanup for every record at once (one connector-scoped
                # event normally, chunked id lists for a KB whose points predate the
                # membership arrays), then the entity cleanup, which the indexing
                # service runs and retries.
                events = build_connector_cleanup_events(
                    org_id=org_id,
                    connector_id=kb_id,
                    vector_membership_backfilled=result.get(
                        "vector_membership_backfilled", False
                    ),
                    vector_membership_backfill_exhausted=result.get(
                        "vector_membership_backfill_exhausted", False
                    ),
                    connector_name=result.get("connector_name"),
                    # None (the graph did not say) reaches the entity cleanup as None.
                    record_group_ids=result.get("record_group_ids"),
                    virtual_record_ids=result.get("virtual_record_ids", []),
                )
            # "Could not confirm", not "still there": a rival delete finished the KB first, or the store
            # applied the delete and its answer was lost. Every store removes the app last, after checking
            # nothing of the KB remains, so a KB that reads as gone is deleted; its cleanup events go out as
            # after a confirmed delete, built without the lost answer.
            elif await self.graph_provider.get_document(
                kb_id, CollectionNames.APPS.value, raise_on_error=True
            ) is None:
                self.logger.warning("Knowledge base %s is already deleted from the graph", kb_id)
                events = build_gone_connector_cleanup_events(
                    org_id=org_id, connector_id=kb_id, connector_name=Connectors.KNOWLEDGE_BASE.value,
                )
            else:
                # the provider's "error" can be exception text, so it stays in the log
                self.logger.warning(
                    "⚠️ Failed to delete knowledge base %s: %s",
                    kb_id, (result or {}).get("error"),
                )
                # What this attempt did delete: the retry lists only what is left.
                await purge_paid_results_of_gone(
                    self.graph_provider, self.config_service, self.logger, org_id, paid_result_record_ids,
                )
                return {
                    "success": False,
                    "reason": action_failed("delete this knowledge base"),
                    "code": 500,
                }
            published = 0
            for event in events:
                try:
                    await self._publish_with_retry(event, kb_id)
                    published += 1
                except Exception as e:
                    log_cleanup_publish_failure(self.logger, event, f"KB {kb_id}", e)
            if events and published != len(events):
                self.logger.error(
                    f"Published only {published}/{len(events)} vector-cleanup "
                    f"event(s) for KB {kb_id}; some embeddings were not cleaned up"
                )
            await free_lane_of_deleted_connector(self.logger, kb_id)
            await self._erase_publications(org_id, kb_id)
            await purge_paid_results(self.config_service, self.logger, org_id, paid_result_record_ids)
            await self._drop_from_agent_knowledge(kb_id)
            return _deleted()

    def _start_storage_cleanup(self, org_id: str, kb_id: str) -> None:
        # Fire-and-forget: etcd config + blob storage cleanup runs in the
        # background so the API response is not blocked (mirrors the async
        # connector-delete pattern in event_service._handle_delete).
        task = asyncio.create_task(
            self._cleanup_kb_storage(org_id, kb_id),
            name=f"kb-cleanup-{kb_id}",
        )
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)

    async def _drop_from_agent_knowledge(self, kb_id: str) -> None:
        """Agents whose knowledge limit named the KB lose it. A failure leaves a stale id that matches nothing."""
        try:
            await drop_from_agent_knowledge(self.graph_provider, kb_id)
        except Exception as e:
            self.logger.warning("agent_knowledge.drop_failed errorType=%s choice=left_stale", type(e).__name__)

    async def _erase_publications(self, org_id: str, kb_id: str) -> None:
        """A deleted knowledge base takes its publications with it (P2.13, C-14 rule), flag on or off. A failure
        here leaves orphans that grant nothing (their container is gone) and are pruned at the next read."""
        try:
            await KnowledgePublications(self.graph_provider, self.config_service).erase_container(
                org_id, container_id("kb", kb_id)
            )
        except Exception as e:
            self.logger.warning("publications.erase_failed errorType=%s choice=prune_on_read", type(e).__name__)
    async def _schedule_upload_removal(
        self,
        kb_id: str,
        *,
        org_id: Optional[str] = None,
        record_ids: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        """Publish the removal of the uploaded files a delete will take, before the delete.

        After the graph delete nothing points at these files, so a lost event
        would strand them for good. The consumer purges only files no record
        lists any more, and retries while the records are still there. With
        ``record_ids``, only those records and what they contain count; without
        it, the whole knowledge base. Returns the 503 to send back when the
        removal could not be scheduled (nothing is deleted then); None otherwise.
        """
        try:
            files = await self.graph_provider.get_uploaded_document_ids(
                kb_id, under_record_ids=record_ids
            )
            if files and not org_id:
                org_id = await self._org_of_records(kb_id, record_ids or [])
        except Exception as e:
            self.logger.error(
                "Could not list the uploaded files a delete in knowledge base %s would remove; "
                "nothing was deleted: %s", kb_id, e,
            )
            return {
                "success": False,
                "code": 503,
                "reason": "We couldn't list these files, so nothing was deleted. Please try again.",
            }
        for event in build_stored_document_cleanup_events(
            org_id=org_id, document_ids=files, connector_id=kb_id
        ):
            try:
                await self._publish_with_retry(event, kb_id)
            except Exception as e:
                log_cleanup_publish_failure(self.logger, event, f"KB {kb_id}", e)
                return {
                    "success": False,
                    "code": 503,
                    "reason": (
                        "We couldn't schedule the removal of these files, so nothing was "
                        "deleted. Please try again."
                    ),
                }
        return None

    async def abandon_uploads(
        self, kb_id: str, user_id: str, org_id: str, document_ids: list[str]
    ) -> dict:
        """Schedule the removal of uploaded files whose record creation had an unknown outcome.

        The consumer keeps any file a record of this knowledge base lists, so a
        record that was committed before the failure keeps its file.
        """
        ids = sorted({d for d in document_ids if isinstance(d, str) and d})
        if len(ids) > MAX_ABANDONED_UPLOAD_IDS:
            return {
                "success": False,
                "code": 400,
                "reason": f"At most {MAX_ABANDONED_UPLOAD_IDS} files can be abandoned at once.",
            }
        _user_key, _role, error = await self._resolve_user_and_kb_access(
            kb_id, user_id, required_roles=["OWNER", "WRITER"]
        )
        if error:
            return error
        try:
            infos = await StorageDocuments(self.config_service, self.logger).info_many(org_id, ids) if ids else {}
        except StorageUploadError as e:
            self.logger.warning("Could not read the uploads abandoned in KB %s; nothing removed: %s", kb_id, e)
            return {
                "success": False,
                "code": 503,
                "reason": "We couldn't check these files. Please try again.",
            }
        # Only this caller's own uploads to this knowledge base: the ids come from the request body. Storage files
        # a document under "<org>/PipesHub/<path>" (getFullDocumentPath, storage/utils/utils.ts).
        folder = f"{org_id}/PipesHub/{KB_UPLOADS_PREFIX}{user_id}"
        owned = [
            d for d in ids
            if (info := infos.get(d)) is not None
            and info.tags.get("connectorId") == kb_id
            and info.document_path is not None
            and (info.document_path == folder or info.document_path.startswith(f"{folder}/"))
        ]
        if len(owned) < len(ids):
            self.logger.warning(
                "Ignoring %d of %d abandoned upload id(s) for KB %s: gone, or not uploaded to it by the caller",
                len(ids) - len(owned), len(ids), kb_id,
            )
        for event in build_stored_document_cleanup_events(
            org_id=org_id,
            document_ids=owned,
            connector_id=kb_id,
            reason=STORED_DOCUMENTS_REASON_UPLOAD_ABANDONED,
        ):
            try:
                await self._publish_with_retry(event, kb_id)
            except Exception as e:
                log_cleanup_publish_failure(self.logger, event, f"KB {kb_id}", e)
                return {
                    "success": False,
                    "code": 503,
                    "reason": "We couldn't schedule the removal of these files. Please try again.",
                }
        return {"success": True, "code": 202, "count": len(owned)}

    async def _org_of_records(self, kb_id: str, record_ids: List[str]) -> str:
        # Reads raise: a failed read must stop the delete, not look like "no organisation".
        for record_id in record_ids:
            record = await self.graph_provider.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record and record.get("connectorId") == kb_id and record.get("orgId"):
                return str(record["orgId"])
        kb = await self.graph_provider.get_document(kb_id, CollectionNames.APPS.value, raise_on_error=True)
        if kb and kb.get("orgId"):
            return str(kb["orgId"])
        raise ValueError(f"No record of knowledge base {kb_id} names its organisation")

    async def _publish_with_retry(self, event: dict, kb_id: str) -> None:
        async def publish() -> None:
            if await self.kafka_service.publish_event("record-events", event) is False:
                raise RuntimeError("the message broker did not accept the event")

        await retry_async(
            publish,
            logger=self.logger,
            description=f"publish {event['eventType']} for KB {kb_id}",
        )

    async def _cleanup_kb_storage(self, org_id: str, kb_id: str) -> None:
        """Background task: hand shared content over, then delete the KB's
        blob storage; an unfinished release keeps its intent for a retry."""
        cleanup_helper = StorageCleanupHelper(self.logger, self.graph_provider, self.config_service)
        try:
            await release_connector_storage(
                self.logger, cleanup_helper, self.config_service, org_id=org_id, connector_id=kb_id,
            )
        finally:
            await cleanup_helper.close()

    def _build_kb_folder_record(
        self,
        kb_id: str,
        folder_id: str,
        name: str,
        org_id: str,
        parent_folder_id: Optional[str],
    ) -> FileRecord:
        """Build the FileRecord for a KB folder, matching the fields the direct-AQL
        create_folder path wrote (mime folder, COMPLETED status, UPLOAD/KB markers)."""
        ts = get_epoch_timestamp_in_ms()
        return FileRecord(
            id=folder_id,
            org_id=org_id,
            record_name=name,
            record_type=RecordType.FILE,
            external_record_id=folder_id,
            origin=OriginTypes.UPLOAD,
            connector_name=Connectors.KNOWLEDGE_BASE,
            connector_id=kb_id,
            external_record_group_id=kb_id,
            parent_external_record_id=parent_folder_id or None,
            version=0,
            mime_type=MimeTypes.FOLDER.value,
            weburl=f"/kb/{kb_id}/folder/{folder_id}",
            is_file=False,
            extension=None,
            size_in_bytes=0,
            indexing_status=ProgressStatus.COMPLETED.value,
            extraction_status=ProgressStatus.COMPLETED.value,
            inherit_permissions=True,
            created_at=ts,
            updated_at=ts,
            source_created_at=ts,
            source_updated_at=ts,
        )

    async def create_folder_in_kb(
        self,
        kb_id: str,
        name: str,
        user_id: str,
        org_id: str,
    ) -> Optional[Dict]:
        """Create folder in KB root"""
        try:
            self.logger.info(f"🚀 Creating folder '{name}' in KB {kb_id} root")

            if not name or not name.strip():
                return {"success": False, "code": 400, "reason": "Folder name is required"}
            name = name.strip()
            if is_dot_folder_name(name):
                return {"success": False, "code": 400, "reason": FOLDER_NAME_DOT_REASON}

            # Validate user and permissions
            validation_result = await self.graph_provider._validate_folder_creation(kb_id, user_id, org_id=org_id)
            if not validation_result["valid"]:
                return self._validation_failure(validation_result, "create this folder")
            if (deleting := await self._refuse_if_deleting(kb_id)):
                return deleting

            # Check for name conflicts in KB root
            existing_folder = await self.graph_provider.find_folder_by_name_in_parent(
                kb_id=kb_id,
                folder_name=name,
                parent_folder_id=None,  # KB root
            )

            if existing_folder:
                return {
                    "success": False,
                    "code": 409,
                    "reason": f"Folder '{name}' already exists in KB root"
                }

            # Create folder through the shared entities processor (same graph-write
            # path connectors use): records+files+isOfType, belongsTo→apps/<kbId>,
            # inheritPermissions. Folders are created COMPLETED and emit no event.
            folder_id = str(uuid.uuid4())
            folder_record = self._build_kb_folder_record(
                kb_id, folder_id, name, org_id, parent_folder_id=None
            )
            processor = await self.processor_for_kb(kb_id)
            await processor.on_new_records([(folder_record, [])])
            # Folders are born COMPLETED, so they never pass through the indexing
            # hook. They carry no virtualRecordId today and so cannot appear in an
            # accessible-record map — this keeps the KB's entry honest if that changes.
            await notify_kb_records_changed(kb_id, org_id)

            return {
                "id": folder_id,
                "name": name,
                "webUrl": folder_record.weburl,
                "exists": False,
                "success": True,
            }

        except Exception as e:
            self.logger.error(f"❌ KB folder creation failed: {str(e)}")
            return _failed(e, action_failed("create this folder"))

    async def create_nested_folder(
        self,
        kb_id: str,
        parent_folder_id: str,
        name: str,
        user_id: str,
        org_id: str,
    ) -> Optional[Dict]:
        """Create folder inside another folder"""
        try:
            self.logger.info(f"🚀 Creating nested folder '{name}' in folder {parent_folder_id}")

            if not name or not name.strip():
                return {"success": False, "code": 400, "reason": "Folder name is required"}
            name = name.strip()
            if is_dot_folder_name(name):
                return {"success": False, "code": 400, "reason": FOLDER_NAME_DOT_REASON}

            # Validate user and permissions
            validation_result = await self.graph_provider._validate_folder_creation(kb_id, user_id, org_id=org_id)
            if not validation_result["valid"]:
                return self._validation_failure(validation_result, "create this folder")
            if (deleting := await self._refuse_if_deleting(kb_id)):
                return deleting

            if not await self.graph_provider.validate_folder_in_kb(kb_id, parent_folder_id):
                return await self._destination_folder_refusal(
                    kb_id,
                    parent_folder_id,
                    "create a folder in it",
                    "The parent folder was not found in this knowledge base.",
                )

            if await self._exceeds_folder_depth(parent_folder_id, 1):
                return {"success": False, "code": 400, "reason": FOLDER_DEPTH_LIMIT_REASON}

            # Check for name conflicts in parent location
            existing_folder = await self.graph_provider.find_folder_by_name_in_parent(
                kb_id=kb_id,
                folder_name=name,
                parent_folder_id=parent_folder_id,
            )

            if existing_folder:
                location = "this folder" if parent_folder_id else "KB root"
                return {
                    "success": False,
                    "code": 409,
                    "reason": f"Folder '{name}' already exists in {location}"
                }

            # Create nested folder through the shared entities processor. The parent
            # linkage is a PARENT_CHILD edge from the parent folder's _key.
            folder_id = str(uuid.uuid4())
            folder_record = self._build_kb_folder_record(
                kb_id, folder_id, name, org_id, parent_folder_id=parent_folder_id
            )
            processor = await self.processor_for_kb(kb_id)
            await processor.on_new_records([(folder_record, [])])
            # Folders are born COMPLETED, so they never pass through the indexing
            # hook. They carry no virtualRecordId today and so cannot appear in an
            # accessible-record map — this keeps the KB's entry honest if that changes.
            await notify_kb_records_changed(kb_id, org_id)

            return {
                "id": folder_id,
                "name": name,
                "webUrl": folder_record.weburl,
                "exists": False,
                "success": True,
            }

        except Exception as e:
            self.logger.error(f"❌ Nested folder creation failed: {str(e)}")
            return _failed(e, action_failed("create this folder"))

    async def updateFolder(
        self,
        folder_id: str,
        kb_id: str,
        user_id: str,
        name: str
    ) -> Dict:
        try:
            self.logger.info(f"🚀 Updating folder {folder_id} in KB {kb_id}")
            user_key, user_role, err = await self._resolve_user_and_kb_access(
                kb_id, user_id, required_roles=["OWNER", "WRITER"],
                for_write=True,
            )
            if err:
                return err

            # Validate the new name before touching the DB (avoids a 500 on None/empty).
            if not name or not name.strip():
                return {"success": False, "code": 400, "reason": "Folder name is required"}
            name = name.strip()
            if is_dot_folder_name(name):
                return {"success": False, "code": 400, "reason": FOLDER_NAME_DOT_REASON}

            # Validate that folder exists and belongs to the KB
            folder_exists = await self.graph_provider.validate_folder_in_kb(
                kb_id, folder_id, visibility=RecordVisibility.ALL
            )
            if not folder_exists:
                self.logger.warning(f"⚠️ Folder {folder_id} not found in KB {kb_id}")
                return {
                    "success": False,
                    "reason": "Folder not found in knowledge base",
                    "code": 404
                }

            # Get current folder details to check if name actually changed
            current_folder = await self.graph_provider.get_document(folder_id, "records")
            if not current_folder:
                return {
                    "success": False,
                    "reason": "Folder not found",
                    "code": 404
                }
            
            current_name = current_folder.get("recordName", "")
            
            # Early exit if name hasn't changed. Case counts: "reports" -> "Reports"
            # is a rename the user asked for, and the stored path follows the name.
            if current_name == name:
                self.logger.info(f"↩️ Folder name unchanged, skipping update")
                return {
                    "success": True,
                    "code": 200,
                    "reason": "Folder name unchanged"
                }

            # Resolve parent to check siblings in correct location
            parent_info = await self.graph_provider.get_record_parent_info(folder_id)
            parent_folder_id = parent_info.get("id") if parent_info and parent_info.get("type") == "record" else None
            
            # Check for name conflicts with sibling folders
            existing_folder = await self.graph_provider.find_folder_by_name_in_parent(
                kb_id=kb_id,
                folder_name=name,
                parent_folder_id=parent_folder_id,
                exclude_folder_id=folder_id,
            )

            if existing_folder:
                location = "this folder" if parent_folder_id else "collection root"
                return {
                    "success": False,
                    "code": 409,
                    "reason": f"Folder '{name}' already exists in {location}"
                }

            # Rename through the shared processor: fetch the existing folder record so
            # all other fields are preserved, change the name, and route as a metadata
            # update (writes records.recordName + files.name, emits no reindex event).
            folder_record = await self.graph_provider.get_file_record_by_id(folder_id)
            if not folder_record:
                return {
                    "success": False,
                    "reason": "Folder not found",
                    "code": 404
                }
            folder_record.record_name = name
            folder_record.updated_at = get_epoch_timestamp_in_ms()
            processor = await self.processor_for_kb(kb_id)
            await processor.on_record_metadata_update(await self._keep_creator(folder_record))
            self.logger.info(f"✅ Folder updated successfully: {folder_id} by user {user_id}")
            return {
                "success": True,
                "code": 200,
                "reason": "Updated folder successfully"
            }
        except Exception as e:
            self.logger.error(f"Failed to update folder {folder_id} for knowledge base {kb_id}: {str(e)}")
            return _failed(e, action_failed("rename this folder"))

    async def delete_folder(
        self,
        kb_id: str,
        folder_id: str,
        user_id: str
    ) -> Dict:
        """Delete a folder """
        try:
            self.logger.info(f" Deleting folder {folder_id} in  knowledge base {kb_id}")
            user_key, user_role, err = await self._resolve_user_and_kb_access(
                kb_id, user_id, required_roles=["OWNER", "WRITER"],
                permission_denied_reason="User lacks permission to delete folder",
                for_write=True,
            )
            if err:
                return err
            # Validate that folder exists and belongs to the KB
            folder_exists = await self.graph_provider.validate_folder_in_kb(
                kb_id, folder_id, visibility=RecordVisibility.ALL
            )
            if not folder_exists:
                self.logger.warning(f"⚠️ Folder {folder_id} not found in KB {kb_id}")
                return {
                    "success": False,
                    "reason": "Folder not found in knowledge base",
                    "code": 404
                }

            # Delete through the unified recursive delete: the folder id is one root,
            # which cascades to remove the folder + all descendants (records/subfolders +
            # edges + files docs) and publishes a deleteRecord event per contained file,
            # so the router does not need to publish eventData for this path.
            processor = await self.processor_for_kb(kb_id)
            soft_delete = await is_soft_delete_enabled(processor.config_service)
            if not soft_delete:
                # The trash keeps uploaded files until the purge.
                refused = await self._schedule_upload_removal(kb_id, record_ids=[folder_id])
                if refused:
                    return refused
            cascade_result = await processor.on_records_deleted_cascade(
                [folder_id], kb_id, delete_source=DeleteSource.USER, deleted_by_user_id=user_key,
                soft_delete=soft_delete,
            )
            if not (cascade_result and cascade_result.get("success")):
                # The recursive delete itself failed (not just the cleanup-event
                # publish) — do not report a success the graph doesn't back up.
                return self._mutation_failure(cascade_result, "delete this folder")
            self.logger.info(f"🎉 Folder {folder_id} and ALL contents deleted successfully by {user_id}")
            response = {
                "success": True,
                "reason": "Folder and all contents deleted successfully",
                "code": 200,
            }
            if (cascade_result or {}).get("vectorCleanupPending"):
                # Graph deletion committed; only the vector-cleanup event publish
                # failed after retries. Report the deletion as what it is
                # (successful) while flagging that embeddings need reconciliation.
                response["vectorCleanupPending"] = True
                response["vectorCleanupFailedRecordIds"] = cascade_result.get("vectorCleanupFailedRecordIds", [])
            return response

        except Exception as e:
            self.logger.error(f"❌ Failed to delete folder: {str(e)}")
            return _failed(e, action_failed("delete this folder"))

    async def _record_edit_context(self, user_id: str, record_id: str) -> tuple[dict | None, dict | None]:
        """(the record's KB context, None) when the user may edit it, else (None, refusal)."""
        # The user first: the KB context read answers None when it fails, so an outage would read as a missing record.
        if not bound_org_id():
            return None, _no_org()
        user, refusal = await self._read_or_refusal(
            get_caller_user(self.graph_provider, user_id, raise_on_error=True, org_id=bound_org_id())
        )
        if refusal:
            return None, refusal
        kb_context = await self.graph_provider._get_kb_context_for_record(record_id)
        if not kb_context:
            return None, {
                "success": False,
                "code": 404,
                "reason": "Knowledge base context not found for record",
            }
        if not user:
            return None, {
                "success": False,
                "code": 404,
                "reason": f"User not found for user_id: {user_id}",
            }
        user_key = user.get("id") or user.get("_key")
        user_role = await self.graph_provider.get_user_kb_permission(
            kb_context.get("kb_id"), user_key, org_id=_ambient_org()
        )
        if not user_role:
            # No role on the KB → hide existence (404), consistent with the read path.
            return None, {
                "success": False,
                "code": 404,
                "reason": "Record not found",
            }
        if user_role not in ["OWNER", "WRITER"]:
            return None, {
                "success": False,
                "code": 403,
                "reason": "User lacks permission to edit records",
            }
        return kb_context, None

    async def update_record(
        self,
        user_id: str,
        record_id: str,
        updates: Dict,
        file_metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict]:
        """
        Update a record directly in KB root (not in any folder).
        Only OWNER and WRITER can update; READER and COMMENTER cannot.
        """
        try:
            self.logger.info(f"🚀 Updating record {record_id}")

            kb_context, refusal = await self._record_edit_context(user_id, record_id)
            if refusal:
                return refusal
            if (deleting := await self._refuse_if_deleting(kb_context["kb_id"])):
                return deleting

            # Check for file rename duplicate conflicts
            if "recordName" in updates:
                new_name = updates["recordName"]
                if not new_name or not str(new_name).strip():
                    return {"success": False, "code": 400, "reason": "Record name cannot be empty"}
                new_name = str(new_name).strip()
                updates["recordName"] = new_name

                # Get current record details
                current_record = await self.graph_provider.get_document(record_id, "records")
                if not current_record:
                    return {
                        "success": False,
                        "code": 404,
                        "reason": "Record not found",
                    }
                
                # Get file metadata to check if this is a file (not a folder)
                file_doc = await self.graph_provider.get_document(record_id, "files")
                if file_doc and file_doc.get("isFile"):
                    # This is a file - check for duplicate file names
                    current_name = current_record.get("recordName", "")
                    
                    # Skip check if name unchanged
                    if current_name.lower() != new_name.lower():
                        # Resolve parent
                        parent_info = await self.graph_provider.get_record_parent_info(record_id)
                        parent_folder_id = parent_info.get("id") if parent_info and parent_info.get("type") == "record" else None
                        
                        mime_type = self._file_mime_type(current_record, file_doc)
                        existing_file = await self.graph_provider.find_file_by_name_in_parent(
                            kb_id=kb_context.get("kb_id"),
                            file_name=new_name,
                            mime_type=mime_type,
                            parent_folder_id=parent_folder_id,
                            exclude_record_id=record_id,
                        )
                        
                        if existing_file:
                            location = "this folder" if parent_folder_id else "this location"
                            return {
                                "success": False,
                                "code": 409,
                                "reason": f"A file named '{new_name}' already exists in {location}",
                            }

            # Load the existing record so all fields are preserved on re-upsert.
            record = await self.graph_provider.get_file_record_by_id(record_id)
            if not record:
                return {"success": False, "code": 404, "reason": "Record not found"}

            if file_metadata is not None and is_pushed_revision(record.external_revision_id):
                # A pushed record's bytes come only from a push: a replaced file would leave its
                # revision naming content the storage document no longer holds.
                return {
                    "success": False,
                    "code": 409,
                    "reason": (
                        "RECORD_IS_PUSHED: this record was pushed through the API. "
                        "Push a new version of it instead of replacing its file."
                    ),
                }

            timestamp = get_epoch_timestamp_in_ms()
            if "recordName" in updates:
                record.record_name = updates["recordName"]
            extra_keys = [k for k in updates.keys() if k != "recordName"]
            if extra_keys:
                self.logger.warning(f"update_record ignoring unmapped update keys: {extra_keys}")
            record.updated_at = timestamp
            await self._keep_creator(record)

            processor = await self.processor_for_kb(kb_context["kb_id"])
            if file_metadata is not None:
                # Content changed (new blob uploaded): bump revision so the record is
                # re-persisted, force reindex, and emit updateRecord (Qdrant refresh).
                if parse_origin(record.source_timestamp_origin) is SourceTimestampOrigin.CONTENT:
                    # The old content's date goes with it; indexing dates the new one.
                    stored = await self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value) or {}
                    record.source_created_at = stored.get(UPLOAD_SOURCE_CREATED_FIELD) or record.created_at
                record.source_updated_at = file_metadata.get("lastModified", timestamp)
                # Node stamps receivedAt off the clock its missing-lastModified fallback
                # reads, before the storage upload; ``timestamp`` comes after that upload.
                received_at = epoch_ms(file_metadata.get("receivedAt")) or timestamp
                record.source_timestamp_origin = upload_origin(record.source_updated_at, received_at).value
                record.external_revision_id = str(timestamp)
                size = file_metadata.get("size")
                if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                    record.size_in_bytes = size
                await processor.on_record_content_update(record)
            else:
                # Metadata-only (rename): persists records.recordName + files.name, no event.
                await processor.on_record_metadata_update(record)

            # Router enriches the response and publishes nothing (processor already did),
            # so return the shape it consumes without eventData.
            updated_doc = await self.graph_provider.get_document(record_id, "records")
            return {
                "success": True,
                "updatedRecord": updated_doc or {},
                "recordId": record_id,
                "timestamp": timestamp,
            }

        except Exception as e:
            self.logger.error(f"❌ Failed to update KB record: {str(e)}")
            return _failed(e, action_failed("update this file"))

    async def delete_records_in_kb(
        self,
        kb_id: str,
        record_ids: List[str],
        user_id: str,
    ) -> Optional[Dict]:
        """
        Delete multiple records from KB root (not in any folder)
        """
        try:
            self.logger.info(f"🚀 Bulk deleting {len(record_ids)} records from KB {kb_id} root")

            user_key, user_role, err = await self._resolve_user_and_kb_access(
                kb_id, user_id, required_roles=["OWNER", "WRITER"],
                for_write=True,
            )
            if err:
                return err

            # Delete through the shared processor: recursively deletes each record + its
            # subtree, cascades all edges + type docs, publishes a deleteRecord per
            # indexed record (Qdrant cleanup). Returns the provider result for the response.
            processor = await self.processor_for_kb(kb_id)
            soft_delete = await is_soft_delete_enabled(processor.config_service)
            if not soft_delete:
                # The trash keeps uploaded files until the purge.
                refused = await self._schedule_upload_removal(kb_id, record_ids=record_ids)
                if refused:
                    return refused
            result = await processor.on_records_deleted_cascade(
                record_ids, kb_id, delete_source=DeleteSource.USER, deleted_by_user_id=user_key,
                soft_delete=soft_delete,
            )
            if result and result.get("success"):
                result.pop("eventData", None)
                # Bulk-delete best practice: none of the requested ids matched (foreign /
                # non-existent / not in this KB) → 404. Partial success stays 200 with the
                # failed ids surfaced in failed_records.
                if result.get("total_requested", 0) > 0 and result.get("successfully_deleted", 0) == 0:
                    return {
                        "success": False,
                        "code": 404,
                        "reason": "No matching records found in this knowledge base",
                        "failed_records": result.get("failed_records", []),
                    }
                result.setdefault("message", f"Deleted {result.get('successfully_deleted', 0)} record(s) from KB root")
                result.setdefault("deleteType", "kb_records")
                return result
            else:
                return self._mutation_failure(result, "delete these files")

        except Exception as e:
            self.logger.error(f"❌ Failed to delete KB records: {str(e)}")
            return _failed(e, action_failed("delete these files"))

    async def delete_records_in_folder(
        self,
        kb_id: str,
        folder_id: str,
        record_ids: List[str],
        user_id: str,
    ) -> Optional[Dict]:
        """
        Delete multiple records from a specific folder
        """
        try:
            self.logger.info(f"🚀 Bulk deleting {len(record_ids)} records from folder {folder_id} in KB {kb_id}")

            user_key, user_role, err = await self._resolve_user_and_kb_access(
                kb_id, user_id, required_roles=["OWNER", "WRITER"],
                for_write=True,
            )
            if err:
                return err

            # Validate folder exists in KB
            folder_exists = await self.graph_provider.validate_folder_exists_in_kb(kb_id, folder_id)
            if not folder_exists:
                return {
                    "success": False,
                    "reason": "Folder not found in knowledge base",
                    "code": 404
                }

            # Containment is checked by the delete query itself: an id from another
            # folder, the KB root, or moved out since the request began is kept and
            # reported as failed. Its files are safe in the removal scheduled here,
            # since the consumer skips any file a record still lists.
            processor = await self.processor_for_kb(kb_id)
            soft_delete = await is_soft_delete_enabled(processor.config_service)
            if not soft_delete:
                # The trash keeps uploaded files until the purge.
                refused = await self._schedule_upload_removal(kb_id, record_ids=record_ids)
                if refused:
                    return refused
            result = await processor.on_records_deleted_cascade(
                record_ids, kb_id, within_folder_id=folder_id,
                delete_source=DeleteSource.USER, deleted_by_user_id=user_key,
                soft_delete=soft_delete,
            )
            if result and result.get("success"):
                result.pop("eventData", None)
                # Bulk-delete best practice: none of the requested ids matched → 404.
                # Partial success stays 200 with failed ids in failed_records.
                if result.get("total_requested", 0) > 0 and result.get("successfully_deleted", 0) == 0:
                    return {
                        "success": False,
                        "code": 404,
                        "reason": "No matching records found in this folder",
                        "failed_records": result.get("failed_records", []),
                    }
                result.setdefault("message", f"Deleted {result.get('successfully_deleted', 0)} record(s) from folder")
                result.setdefault("deleteType", "folder_records")
                return result
            else:
                return self._mutation_failure(result, "delete these files")

        except Exception as e:
            self.logger.error(f"❌ Failed to delete folder records: {str(e)}")
            return _failed(e, action_failed("delete these files"))

    async def restore_record(
        self,
        record_id: str,
        user_id: str,
        org_id: str,
        outside: ConnectionCheck | None = None,
    ) -> dict:
        """Bring a deleted KB file or folder back from the trash, with everything
        deleted along with it.

        A delete action puts everything it reaches in one batch (a folder and
        its contents, a file and its attachments, a multi-select), and restore
        brings that batch back whole. It needs the role the delete needed. It
        is refused while the folder the item was in is still in the trash, and
        when another item has taken the item's source id since. An item whose
        name is now used by another one beside it comes back as
        "name (restored)". Restored files are indexed again: their vectors went
        when they were deleted. ``outside`` names the ids a connected app may
        not reach; a batch holding any of them is refused whole, and an item
        that is not in the trash is refused the same way.
        """
        try:
            if not await is_soft_delete_enabled(self.config_service):
                return {"success": False, "code": 403, "reason": RESTORE_TURNED_OFF_REASON}
            record, refusal = await self._read_or_refusal(
                self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
            )
            if refusal:
                return refusal
            # Another org's record answers exactly like a missing one, so ids can't be probed.
            if not record or not org_id or record.get("orgId") != org_id:
                return {"success": False, "code": 404, "reason": not_found("This item")}
            if (
                record.get("origin") != OriginTypes.UPLOAD.value
                and record.get("connectorName") != Connectors.KNOWLEDGE_BASE.value
            ):
                return {
                    "success": False,
                    "code": 403,
                    "reason": (
                        "Only files and folders from a collection can be restored here. An item from a "
                        "connected app comes back on its own once it is in that app again: restore it "
                        "there, and it returns at the next sync."
                    ),
                }
            kb_id = record.get("connectorId")
            user_key, user_role, err = await self._resolve_user_and_kb_access(kb_id, user_id, for_write=True, org_id=org_id)
            if err:
                return err
            if is_live_record(record):
                if outside is not None and await outside(kb_id, [record_id], []):
                    return {"success": False, "code": 403, "reason": CONNECTION_OUTSIDE_MESSAGE}
                if self._owes_restore_reindex(record):
                    return await self._requeue_restored_file(record_id, record, kb_id, user_role)
                return {
                    "success": True,
                    "code": 200,
                    "message": "This item isn't in the trash, so there was nothing to restore.",
                    "batchId": None,
                    "restoredRecords": [],
                }

            batch_id = record.get("deleteBatchId")
            batch = await self.graph_provider.get_records_in_delete_batch(batch_id, org_id) if batch_id else []
            members = [item for item in batch if item["record"].get("connectorId") == kb_id]
            member_ids = {item["record"]["_key"] for item in members}
            if record_id not in member_ids:
                return {"success": False, "code": 409, "reason": RESTORE_CHANGED_REASON}
            if outside is not None and await outside(kb_id, [], members):
                return {"success": False, "code": 403, "reason": CONNECTION_OUTSIDE_MESSAGE}

            single_file = len(members) == 1 and members[0].get("isFile") is True
            required_roles = RESTORE_FILE_ROLES if single_file else RESTORE_BATCH_ROLES
            if user_role not in required_roles:
                return {
                    "success": False,
                    "code": 403,
                    "reason": (
                        "You need edit access to this collection to restore this item. Ask the "
                        "collection's owner to restore it, or to give you edit access."
                    ),
                }

            name = record.get("recordName") or "This item"
            if parent_refusal := await self._trashed_parent_refusal(name, members, member_ids, kb_id, outside):
                return parent_refusal

            renames = await self._restore_renames(kb_id, members, member_ids)
            if renames is None:
                return {
                    "success": False,
                    "code": 409,
                    "reason": (
                        f"There are already many items named like '{name}' where it would go back. "
                        "Rename or move some of them, then try again."
                    ),
                }

            reindex_ids = [
                item["record"]["_key"]
                for item in members
                if item.get("isFile") is True
                and item["record"].get("indexingStatus") != ProgressStatus.AUTO_INDEX_OFF.value
            ]
            to_reindex = set(reindex_ids)
            # Read before the restore, while the record still shows how it was indexed.
            reembed_ids = {
                item["record"]["_key"]
                for item in members
                if item["record"]["_key"] in to_reindex and reembeds_from_storage(item["record"])
            }
            now = get_epoch_timestamp_in_ms()
            # Written with the restore itself: the re-index is published after it
            # commits, and if that publish is lost the marker is what lets a retry
            # or the stranded sweep queue the file again.
            owed = {
                "indexingStatus": ProgressStatus.NOT_STARTED.value,
                "queuedAtTimestamp": now,
                RESTORED_AT_FIELD: now,
                # The upload the stranded sweep may re-send: its seek is keyed on this.
                STRAND_REPUBLISH_FIELD: True,
            }
            items = [
                {
                    "id": item["record"]["_key"],
                    "name": item["record"].get("recordName"),
                    "trashedExternalRecordId": item["record"].get("trashedExternalRecordId"),
                    "set": dict(owed) if item["record"]["_key"] in to_reindex else {},
                }
                for item in members
            ]
            processor = await self.processor_for_kb(kb_id)
            try:
                # The write checks the folder again, as it can go to the trash after the check above.
                await processor.restore_trashed_records(
                    kb_id, batch_id, items, restore_source=DeleteSource.USER, require_live_parent=True
                )
            except RestoreRefused as refused:
                return await self._restore_refused_response(refused, name, kb_id, batch_id, org_id, outside)

            return await self._finish_restore(
                processor, batch_id, members, renames, reindex_ids, reembed_ids=reembed_ids
            )
        except Exception as e:
            self.logger.error("❌ Failed to restore record %s: %s", record_id, e, exc_info=True)
            return _failed(e, action_failed("restore this item"))

    @staticmethod
    def _owes_restore_reindex(record: dict) -> bool:
        return bool(record.get(RESTORED_AT_FIELD)) and (
            record.get("indexingStatus") == ProgressStatus.NOT_STARTED.value
        )

    async def _requeue_restored_file(
        self, record_id: str, record: dict, kb_id: str, user_role: str | None
    ) -> dict:
        """A retried restore of a file that is back but whose re-index never went out.

        ``record_id`` is passed apart from ``record``: ``get_document`` returns the generic
        ``id`` on Arango, with no ``_key``."""
        if user_role not in RESTORE_FILE_ROLES:
            return {
                "success": False,
                "code": 403,
                "reason": (
                    "You need edit access to this collection to restore this item. Ask the "
                    "collection's owner to restore it, or to give you edit access."
                ),
            }
        processor = await self.processor_for_kb(kb_id)
        reembed_ids = {record_id} if reembeds_from_storage(record) else set()
        response = await self._finish_restore(processor, None, [], {}, [record_id], reembed_ids=reembed_ids)
        response["message"] = (
            "This item was already restored but isn't searchable yet, and we couldn't queue it for "
            "indexing. Try again in a few minutes."
            if response.get("reindexPending")
            else "This item was already restored but wasn't searchable yet. It's now queued for "
            "indexing and will show up in search once that finishes."
        )
        return response

    @staticmethod
    async def _trashed_parent_refusal(
        name: str, members: list[dict], member_ids: set[str], kb_id: str, outside: ConnectionCheck | None,
    ) -> dict | None:
        """The 409 for a batch whose folder is in the trash outside it, else None.

        A connected app whose limit leaves that folder out is told what to do
        without the folder's name or id: a file the limit names does not name
        the folder above it."""
        for item in members:
            parent_id = item.get("parentId")
            if item.get("parentIsDeleted") and parent_id not in member_ids:
                hidden = outside is not None and bool(
                    await outside(kb_id, [], [{"record": {"_key": parent_id}, "parentId": None}])
                )
                if hidden:
                    return {
                        "success": False,
                        "code": 409,
                        "reason": (
                            f"'{name}' was in a folder that is also in the trash. Ask someone who can "
                            f"open that folder to restore it, then restore '{name}'."
                        ),
                    }
                parent = item.get("parentName") or "the folder it was in"
                return {
                    "success": False,
                    "code": 409,
                    "reason": (
                        f"'{name}' was in '{parent}', which is also in the trash. Restore "
                        f"'{parent}' first, then restore '{name}'."
                    ),
                    "parentId": parent_id,
                }
        return None

    async def _restore_refused_response(
        self, refused: RestoreRefused, name: str, kb_id: str, batch_id: str, org_id: str,
        outside: ConnectionCheck | None = None,
    ) -> dict:
        """The answer for a restore the write refused, nothing written.

        The write only says the batch no longer qualifies, so a folder that
        went to the trash meanwhile is looked up again to give its own message.
        """
        try:
            batch = await self.graph_provider.get_records_in_delete_batch(batch_id, org_id)
            members = [item for item in batch if item["record"].get("connectorId") == kb_id]
            parent_refusal = await self._trashed_parent_refusal(
                name, members, {item["record"]["_key"] for item in members}, kb_id, outside,
            )
        except Exception as e:
            self.logger.warning("Could not re-read delete batch %s after a refused restore: %s", batch_id, e)
            parent_refusal = None
        return parent_refusal or {
            "success": False, "code": refused.code, "reason": refused.reason, **refused.details,
        }

    async def _restore_renames(
        self, kb_id: str, members: list[dict], member_ids: set[str]
    ) -> dict[str, str] | None:
        """New names for the batch roots whose name a live sibling has taken.

        Files clash with files and folders with folders, by name alone. Only
        roots can clash: everything else comes back inside a restored folder.
        None when no free name turned up. A failed lookup raises: read as "no
        clash", it would bring the record back under a name already taken.
        """
        gp = self.graph_provider
        live_file_names: dict[str | None, set[str]] = {}
        renames: dict[str, str] = {}
        claimed: set[tuple] = set()
        for item in members:
            parent_id = item.get("parentId")
            if parent_id in member_ids or item.get("parentRelation") == "ATTACHMENT":
                continue
            record = item["record"]
            record_id = record["_key"]
            name = record.get("recordName") or ""
            is_file = item.get("isFile") is True
            if is_file and parent_id not in live_file_names:
                existing = await gp._fetch_existing_file_names_in_parent(
                    kb_id=kb_id, parent_folder_id=parent_id, raise_on_error=True,
                )
                live_file_names[parent_id] = {existing_name for existing_name, _mime in existing}
            candidate = name
            for attempt in range(MAX_RESTORED_NAME_ATTEMPTS + 1):
                if attempt:
                    candidate = restored_name(name, attempt, is_file=is_file)
                key = (parent_id, is_file, candidate.lower())
                if key in claimed:
                    continue
                if is_file:
                    taken = any(
                        variant in live_file_names[parent_id]
                        for variant in gp._normalized_name_variants_lower(candidate)
                    )
                else:
                    taken = await gp.find_folder_by_name_in_parent(
                        kb_id=kb_id,
                        folder_name=candidate,
                        parent_folder_id=parent_id,
                        exclude_folder_id=record_id,
                        raise_on_error=True,
                    )
                if not taken:
                    break
            else:
                return None
            claimed.add(key)
            if candidate != name:
                renames[record_id] = candidate
        return renames

    async def _finish_restore(
        self,
        processor: "DataSourceEntitiesProcessor",
        batch_id: str | None,
        members: list[dict],
        renames: dict[str, str],
        reindex_ids: list[str],
        *,
        reembed_ids: set[str] | None = None,
    ) -> dict:
        """After the restore committed: rename what clashed, then index the files again.

        Files in *reembed_ids* are re-embedded from their stored blocks; the rest
        are indexed from their source. Neither step can undo the restore, so a
        failure is reported, not raised.
        """
        rename_failed: list[str] = []
        for record_id, new_name in renames.items():
            try:
                # The rename path moves the stored content to the new name too.
                renamed = await self.graph_provider.get_file_record_by_id(record_id)
                if renamed is None:
                    raise LookupError(f"record {record_id} not found after restore")
                renamed.record_name = new_name
                renamed.updated_at = get_epoch_timestamp_in_ms()
                await processor.on_record_metadata_update(await self._keep_creator(renamed))
            except Exception as e:
                self.logger.error("❌ Restored record %s but could not rename it: %s", record_id, e)
                rename_failed.append(record_id)

        published: list[str] = []
        if reindex_ids:
            try:
                typed = await self.graph_provider.get_typed_records_batch(reindex_ids)
                reembed = reembed_ids or set()
                for vector_db_only in (True, False):
                    batch = [typed[i] for i in reindex_ids if i in typed and (i in reembed) == vector_db_only]
                    if batch:
                        published += await processor.reindex_existing_records(
                            batch, vector_db_only=vector_db_only
                        )
            except Exception as e:
                self.logger.error("❌ Restored batch %s but could not queue it for indexing: %s", batch_id, e)

        restored: list[dict] = []
        for item in members:
            record_id, original = item["record"]["_key"], item["record"].get("recordName")
            entry = {"recordId": record_id, "name": original}
            if record_id in renames and record_id not in rename_failed:
                entry.update(name=renames[record_id], renamedFrom=original)
            restored.append(entry)
        response: dict = {
            "success": True,
            "code": 200,
            "message": f"Restored {len(restored)} item(s).",
            "batchId": batch_id,
            "restoredRecords": restored,
        }
        reindex_pending = sorted(set(reindex_ids) - set(published or []))
        if reindex_pending:
            response["reindexPending"] = True
            response["reindexPendingRecordIds"] = reindex_pending
            response["reindexPendingReason"] = (
                "Restored, but some files aren't searchable yet because we couldn't queue them for "
                "indexing. PipesHub queues them again on its own within about an hour. To do it "
                "sooner, open each file's menu and choose Start indexing."
            )
        if rename_failed:
            response["renamePendingRecordIds"] = rename_failed
            response["renamePendingReason"] = (
                "Restored, but some items have the same name as another item next to them. Rename "
                "them so you can tell them apart."
            )
        return response

    async def restore_records(
        self,
        record_ids: list[str],
        user_id: str,
        org_id: str,
        outside: ConnectionCheck | None = None,
    ) -> dict:
        """Restore several deleted items, each with the batch it was deleted in.

        Ids from one batch restore it once. Each id gets its own outcome, so
        one refusal does not hold the others back.
        """
        if not record_ids or len(record_ids) > MAX_RESTORE_RECORD_IDS:
            return {
                "success": False,
                "code": 400,
                "reason": f"Choose between 1 and {MAX_RESTORE_RECORD_IDS} items to restore.",
            }
        results: list[dict] = []
        restored_ids: set[str] = set()
        for record_id in dict.fromkeys(record_ids):
            if record_id in restored_ids:
                results.append({
                    "recordId": record_id,
                    "success": True,
                    "code": 200,
                    "message": "Restored together with an item listed before it.",
                })
                continue
            outcome = await self.restore_record(record_id, user_id, org_id, outside)
            if outcome.get("success"):
                restored_ids.update(r["recordId"] for r in outcome.get("restoredRecords", []))
            results.append({"recordId": record_id, **outcome})
        failed = [r for r in results if not r.get("success")]
        if failed and len(failed) == len(results) and all(r.get("errorCode") == "KB_BEING_DELETED" for r in failed):
            return {"success": False, "code": 409, "reason": KB_BEING_DELETED_REASON, "errorCode": "KB_BEING_DELETED"}
        return {
            "success": not failed,
            "code": 200,
            "restoredCount": len(restored_ids),
            "failedCount": len(failed),
            "results": results,
        }

    async def list_trash(
        self, kb_id: str, user_id: str, org_id: str, page: int = 1, limit: int = DEFAULT_TRASH_PAGE_SIZE,
        cursor: str | None = None,
    ) -> dict:
        """One page of the collection's "Recently deleted" list: what this user may restore.

        Each item is what one delete action removed, as restore brings it back
        whole: a folder with its contents, or every item of a multi-select. It
        says where it was, who deleted it and from when the purge may remove it
        for good. Owners and writers see every item; a
        file organizer only single files, as those are all they may restore.

        ``cursor`` (a page's ``nextCursor``) starts the page after the last item
        of that page; ``page`` is then only echoed. Without it, page numbers
        reach the first ``TRASH_TOTAL_CAP`` items, and the total stops there.
        """
        if (
            isinstance(page, bool) or isinstance(limit, bool)
            or not isinstance(page, int) or not isinstance(limit, int)
            or page < 1 or not 1 <= limit <= MAX_TRASH_PAGE_SIZE
            or (cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_TRASH_CURSOR_LENGTH))
        ):
            return {
                "success": False,
                "code": 400,
                "reason": f"Ask for a page from 1 up, with 1 to {MAX_TRASH_PAGE_SIZE} items per page.",
            }
        if cursor is None and (page - 1) * limit >= TRASH_TOTAL_CAP:
            return {"success": False, "code": 400, "errorCode": PAGE_BEYOND_LIMIT, "reason": TRASH_PAGE_BEYOND_LIMIT_REASON}
        try:
            if not await is_soft_delete_enabled(self.config_service):
                return {"success": False, "code": 403, "reason": TRASH_TURNED_OFF_REASON}
            if not org_id:
                return {"success": False, "code": 404, "reason": "Knowledge base not found"}
            _user_key, user_role, err = await self._resolve_user_and_kb_access(
                kb_id, user_id, required_roles=list(RESTORE_FILE_ROLES),
                permission_denied_reason=TRASH_NEEDS_EDIT_ACCESS_REASON, org_id=org_id,
            )
            if err:
                return err
            files_only = user_role not in RESTORE_BATCH_ROLES
            after = None
            if cursor is not None:
                after = _trash_cursor_position(cursor, kb_id, files_only=files_only)
                if after is None:
                    return {"success": False, "code": 400, "reason": TRASH_CURSOR_REFUSED_REASON}
            # One row more than the page says whether a next page exists, whatever the capped total says.
            found = await self.graph_provider.list_trashed_records(
                kb_id, org_id,
                skip=0 if after else (page - 1) * limit, limit=limit + 1,
                single_file_batches_only=files_only,
                after=after, count_cap=TRASH_TOTAL_CAP,
            )
            min_age_ms = await self._trash_min_age_ms()
            rows = found.get("items") or []
            last = rows[limit - 1] if len(rows) > limit else None
            total = found.get("total") or 0
            capped = total > TRASH_TOTAL_CAP
            total = min(total, TRASH_TOTAL_CAP)
            return {
                "success": True,
                "code": 200,
                "items": [self._trash_item(item, min_age_ms) for item in rows[:limit]],
                "pagination": {
                    "page": page,
                    "limit": limit,
                    "totalCount": total,
                    "totalPages": -(-total // limit),
                    "totalCapped": capped,
                    "nextCursor": (
                        _trash_cursor(kb_id, last["batchDeletedAt"], last["batchId"], files_only=files_only) if last else None
                    ),
                },
                "retention": None if min_age_ms is None else {"minAgeMs": min_age_ms},
            }
        except Exception as e:
            self.logger.error("❌ Failed to list the trash of KB %s: %s", kb_id, e, exc_info=True)
            return _failed(e, action_failed("load the recently deleted items"))

    async def _trash_min_age_ms(self) -> int | None:
        """How long the purge keeps an item, or None when the settings can't be read."""
        try:
            return (await load_purge_settings(self.config_service)).min_age_ms
        except Exception as e:
            self.logger.warning("Could not read the trash retention settings: %s", e)
            return None

    @staticmethod
    def _trash_item(item: dict, min_age_ms: int | None) -> dict:
        record = item["record"]
        deleted_at = record.get("deletedAtTimestamp")
        is_folder = item.get("isFile") is False or record.get("mimeType") in FOLDER_MIME_TYPES
        deleted_by = None
        if item.get("deletedByName") or item.get("deletedByEmail"):
            deleted_by = {"name": item.get("deletedByName"), "email": item.get("deletedByEmail")}
        return {
            "id": record["_key"],
            "name": record.get("recordName"),
            "recordType": record.get("recordType"),
            "isFolder": is_folder,
            "mimeType": None if is_folder else (item.get("fileMimeType") or record.get("mimeType")),
            "sizeInBytes": None if is_folder else (item.get("sizeInBytes") or record.get("sizeInBytes")),
            "parentId": item.get("parentId"),
            "parentName": item.get("parentName"),
            "parentInTrash": item.get("parentIsDeleted") is True,
            "itemCount": max(item.get("batchSize") or 1, 1),
            "rootCount": max(item.get("rootCount") or 1, 1),
            "otherRootNames": [name for name in item.get("otherRootNames") or [] if isinstance(name, str)],
            "deletedAtTimestamp": deleted_at,
            "deletedBy": deleted_by,
            "removableAfterTimestamp": (
                deleted_at + min_age_ms if isinstance(deleted_at, int) and min_age_ms is not None else None
            ),
        }

    async def create_kb_permissions(
        self,
        kb_id: str,
        requester_id: str,
        user_ids: List[str],  # External user IDs
        team_ids: List[str],  # External team IDs
        role: str,
    ) -> Optional[Dict]:
        """Optimized version - single AQL query approach"""
        try:
            self.logger.info(f"🚀 Creating {role} permissions for {len(user_ids)} users and {len(team_ids)} teams on KB {kb_id}")

            # Step 1: Validate inputs early
            unique_users = list(dict.fromkeys(user_ids)) if user_ids else []
            unique_teams = list(dict.fromkeys(team_ids)) if team_ids else []

            if not unique_users and not unique_teams:
                return {"success": False, "reason": "No users or teams provided", "code": 400}

            # Role is required for users, but not for teams (teams don't have roles).
            # Retired roles are never granted.
            if unique_users:
                valid_roles = [r.value for r in GrantablePermissionRole]
                if not role or role not in valid_roles:
                    return {"success": False, "reason": f"Invalid role: {role}. Role is required for users.", "code": 400}

            self.logger.info(f"Looking up requester for create_kb_permissions: {requester_id}")
            requester_key, _, err = await self._resolve_user_and_kb_access(
                kb_id, requester_id, required_roles=["OWNER"],
                permission_denied_reason="Only KB owners can grant permissions",
                for_write=True,
            )
            if err:
                return err

            graph_user_ids, resolve_err = await self._resolve_user_ids_to_graph_keys(
                unique_users, requester_id
            )
            if resolve_err:
                return resolve_err

            team_err = await self._teams_not_in_requester_org(unique_teams, requester_id)
            if team_err:
                return team_err

            # The write overwrites an existing edge's role, which would change a
            # member's role past the owner guards (an owner could demote the
            # creator or the last other owner). So only new members are written
            # here; an existing member's role change goes through
            # update_kb_permission. Its guards run first, so a refusal leaves
            # nothing half-done, and it writes last: the requester may be
            # lowering their own role, after which they could not add anyone.
            # Project sync re-shares on every membership change and relies on it.
            existing = await self.graph_provider.get_kb_permissions(kb_id=kb_id, user_ids=graph_user_ids)
            existing_roles = (existing or {}).get("users", {})
            new_user_ids = [g for g in graph_user_ids if g not in existing_roles]
            role_changes = [
                external for external, g in zip(unique_users, graph_user_ids)
                if g in existing_roles and existing_roles[g] != role
            ]
            if role_changes:
                allowed = await self.update_kb_permission(
                    kb_id, requester_id, role_changes, [], role, validate_only=True,
                )
                if not (allowed or {}).get("success"):
                    return allowed

            # Step 2: Single AQL query to do everything at once
            # Pass role even if only teams (it will be ignored for teams)
            result = await self.graph_provider.create_kb_permissions(
                kb_id=kb_id,
                requester_id=requester_id,
                user_ids=new_user_ids,
                team_ids=unique_teams,
                role=role if role else "READER"  # Default for teams (won't be used)
            )

            if result.get("success") and role_changes:
                updated = await self.update_kb_permission(kb_id, requester_id, role_changes, [], role)
                if not (updated or {}).get("success"):
                    # The new members above are already written.
                    await notify_kb_records_changed(kb_id, scope_org=_ambient_org())
                    return _after_write(updated, KB_NEW_MEMBERS_ADDED_ROLES_UNSAVED_REASON)
            if result.get("success"):
                result["updatedUsers"] = role_changes
                self.logger.info(f"✅ Permissions created: {result['grantedCount']} granted")
                # A revoked user keeps reading this KB until the entry
                # expires otherwise: the cache is only invalidated on
                # record-set changes, and a permission edit changes no
                # records. Rare enough that the extra DEL costs nothing.
                await notify_kb_records_changed(kb_id, scope_org=_ambient_org())
                return result
            else:
                return self._mutation_failure(result, "share this knowledge base")

        except Exception as e:
            self.logger.error(f"❌ Failed to create KB permissions: {str(e)}")
            return _failed(e, action_failed("share this knowledge base"))

    async def update_kb_permission(
        self,
        kb_id: str,
        requester_id: str,
        user_ids: List[str],
        team_ids: List[str],
        new_role: str,
        *,
        validate_only: bool = False,
    ) -> Optional[Dict]:
        """Update permissions for users and teams on a knowledge base. With
        ``validate_only`` the guards run and nothing is written."""
        try:
            self.logger.info(f"🚀 Updating permission for {len(user_ids)} users and {len(team_ids)} teams on KB {kb_id} to {new_role}")

            # Check if at least one of user_ids or team_ids is provided
            if not user_ids and not team_ids:
                return {
                    "success": False,
                    "reason": "No users or teams provided for permission update",
                    "code": 400
                }

            # Teams don't have roles - they just have access or not
            # So we can only update user permissions, not team permissions
            if team_ids:
                return {
                    "success": False,
                    "reason": "Teams don't have roles. Only user permissions can be updated.",
                    "code": 400
                }

            self.logger.info(f"Looking up requester by requester: {requester_id}")
            requester_key, _, err = await self._resolve_user_and_kb_access(
                kb_id, requester_id, required_roles=["OWNER"],
                permission_denied_reason="Only KB owners can update permissions",
                for_write=True,
            )
            if err:
                return err

            graph_user_ids, resolve_err = await self._resolve_user_ids_to_graph_keys(
                user_ids, requester_id
            )
            if resolve_err:
                return resolve_err

            # Validate new role
            valid_roles = [r.value for r in GrantablePermissionRole]
            if new_role not in valid_roles:
                return {
                    "success": False,
                    "reason": f"Invalid role. Must be one of: {', '.join(valid_roles)}",
                    "code": 400
                }

            # Get current permissions for all users and teams in a single batch query
            current_permissions = await self.graph_provider.get_kb_permissions(
                kb_id=kb_id,
                user_ids=graph_user_ids,
                team_ids=team_ids
            )

            # Get owner count for the KB
            total_owner_count = await self.graph_provider.count_kb_owners(kb_id=kb_id)

            # Filter out users/teams that don't have permissions (skip them instead of erroring)
            valid_user_ids = []
            skipped_users = []
            if graph_user_ids:
                for graph_user_id in graph_user_ids:
                    if graph_user_id in current_permissions["users"]:
                        valid_user_ids.append(graph_user_id)
                    else:
                        skipped_users.append(graph_user_id)
                        self.logger.warning(
                            f"⚠️ Skipping user {graph_user_id} - no permission found on KB {kb_id}"
                        )

            valid_team_ids = []
            skipped_teams = []
            if team_ids:
                for team_id in team_ids:
                    if team_id in current_permissions["teams"]:
                        valid_team_ids.append(team_id)
                    else:
                        skipped_teams.append(team_id)
                        self.logger.warning(f"⚠️ Skipping team {team_id} - no permission found on KB {kb_id}")

            # Check if we have any valid entities to update
            if not valid_user_ids and not valid_team_ids:
                return {
                    "success": False,
                    "reason": "No users or teams with existing permissions found to update",
                    "code": 404,
                    "skipped_users": skipped_users,
                    "skipped_teams": skipped_teams
                }

            # Fetch KB document to get creator information
            kb_doc = await self.graph_provider.get_document(
                document_key=kb_id,
                collection=CollectionNames.APPS.value
            )
            if not kb_doc:
                return {"success": False, "reason": "KB not found", "code": 404}

            creator_mongo_id = kb_doc.get("createdBy")
            creator_graph_key = None

            # Resolve creator's MongoDB ID to graph key
            if creator_mongo_id:
                if not bound_org_id():
                    return _no_org()
                requester = await self.graph_provider.get_user_by_user_id(user_id=requester_id, org_id=bound_org_id())
                org_id = requester.get("orgId") if requester else None
                if org_id:
                    creator_mapping = await self.graph_provider.get_graph_user_keys_by_mongo_user_ids(
                        [creator_mongo_id],
                        org_id,
                        chunk_size=1
                    )
                    creator_graph_key = creator_mapping.get(creator_mongo_id) if creator_mapping else None
                    if creator_graph_key:
                        self.logger.info(f"🔑 KB creator identified: {creator_graph_key} (Mongo ID: {creator_mongo_id})")

            owners_being_updated = []
            creator_being_updated = []

            for user_id in valid_user_ids:
                current_role = current_permissions["users"].get(user_id)
                if current_role == "OWNER":
                    owners_being_updated.append(user_id)
                    # Check if this owner is the creator
                    if user_id == creator_graph_key:
                        creator_being_updated.append(user_id)

            # Block changes to creator (unless requester IS the creator attempting self-modification)
            # Hidden project collections follow project membership, so another
            # owner may demote the person who first opened the files tab.
            if (
                creator_being_updated
                and requester_key != creator_graph_key
                and not _hidden_kb_follows_project_membership(kb_doc)
            ):
                return {
                    "success": False,
                    "reason": "Cannot change permissions for the collection creator.",
                    "code": 403,
                    "creator": creator_being_updated
                }

            # Non-creator owners cannot touch another owner's role/access
            # But the creator CAN change other owners' permissions.
            # Hidden project collections also let any remaining owner fix a
            # stale first-opener OWNER so member removal can revoke them.
            if (
                requester_key != creator_graph_key
                and not _hidden_kb_follows_project_membership(kb_doc)
            ):
                # Requester is NOT the creator - apply standard owner protection
                other_owners_being_updated = [
                    owner_user_id for owner_user_id in owners_being_updated
                    if owner_user_id != requester_key
                ]
                if other_owners_being_updated:
                    return {
                        "success": False,
                        "reason": "Cannot change permission for other owners.",
                        "code": 403
                    }

            # Bulk Operation Prevention: Cannot perform bulk operations on Owner permissions
            if len(valid_user_ids) > 1 and owners_being_updated:
                # Check if this is a bulk promotion to OWNER (all non-Owners being promoted)
                if new_role == "OWNER" and len(owners_being_updated) == 0:
                    # Bulk promotion to OWNER is allowed but should be logged
                    self.logger.info(f"⚠️ Bulk promotion of {len(valid_user_ids)} users to OWNER role on KB {kb_id}")
                else:
                    # Mixed operation or bulk update of existing Owners - reject
                    return {
                        "success": False,
                        "reason": "Cannot perform bulk operations on Owner permissions. Please update Owners one at a time.",
                        "code": 400
                    }

            # Single Owner Update Validation
            if len(owners_being_updated) == 1 and len(valid_user_ids) == 1:
                owner_user_id = owners_being_updated[0]
                if new_role != "OWNER":
                    # Owner is being downgraded - check minimum requirement using already fetched count
                    if total_owner_count <= 1:
                        return {
                            "success": False,
                            "reason": "Cannot remove all owners from the knowledge base. At least one owner must remain.",
                            "code": 400
                        }
                    self.logger.info(f"⚠️ Downgrading Owner {owner_user_id} to {new_role} on KB {kb_id} (remaining owners: {total_owner_count - 1})")
                # If new_role == "OWNER", it's a no-op (no change), which is fine

            if validate_only:
                return {"success": True}

            # Update permissions using batch update method for valid entities only
            result = await self.graph_provider.update_kb_permission(
                kb_id=kb_id,
                requester_id=requester_key,
                user_ids=valid_user_ids,
                team_ids=valid_team_ids,
                new_role=new_role
            )

            if _mutation_succeeded(result):
                success_msg = f"✅ Permission updated successfully for {len(valid_user_ids)} users and {len(valid_team_ids)} teams"
                if skipped_users or skipped_teams:
                    success_msg += f" (skipped {len(skipped_users)} users and {len(skipped_teams)} teams without permissions)"
                self.logger.info(success_msg)

                # A revoked user keeps reading this KB until the entry
                # expires otherwise: the cache is only invalidated on
                # record-set changes, and a permission edit changes no
                # records. Rare enough that the extra DEL costs nothing.
                await notify_kb_records_changed(kb_id, scope_org=_ambient_org())
                return {
                    "success": True,
                    "userIds": valid_user_ids,
                    "teamIds": valid_team_ids,
                    "newRole": new_role,
                    "kbId": kb_id,
                }
            return self._mutation_failure(result, "update this person's access")

        except Exception as e:
            self.logger.error(f"❌ Failed to update KB permission: {str(e)}")
            return _failed(e, action_failed("update this person's access"))

    async def remove_kb_permission(
        self,
        kb_id: str,
        requester_id: str,
        user_ids: List[str],
        team_ids: List[str],
    ) -> Optional[Dict]:
        """Remove permissions for users and teams from a knowledge base"""
        try:
            self.logger.info(f"🚀 Removing permission for {len(user_ids)} users and {len(team_ids)} teams from KB {kb_id}")

            # Check if at least one of user_ids or team_ids is provided
            if not user_ids and not team_ids:
                return {
                    "success": False,
                    "reason": "No users or teams provided for permission removal",
                    "code": 400
                }

            self.logger.info(f"Looking up requester by requester: {requester_id}")
            # Anyone with access may drop their own permission (leaving a shared
            # project removes its member's edge on the project's hidden collection).
            # The owner and creator checks below still apply to that removal.
            removing_only_self = not team_ids and user_ids == [requester_id]
            requester_key, _, err = await self._resolve_user_and_kb_access(
                kb_id, requester_id,
                required_roles=None if removing_only_self else ["OWNER"],
                permission_denied_reason="Only KB owners can remove permissions",
                for_write=True,
            )
            if err:
                return err

            graph_user_ids, resolve_err = await self._resolve_user_ids_to_graph_keys(
                user_ids, requester_id
            )
            if resolve_err:
                return resolve_err

            # Get current permissions for all users and teams in a single batch query
            current_permissions = await self.graph_provider.get_kb_permissions(
                kb_id=kb_id,
                user_ids=graph_user_ids,
                team_ids=team_ids
            )

            # Filter out users/teams that don't have permissions and check for owner removal
            valid_user_ids = []
            skipped_users = []
            owner_users_to_remove = []

            if graph_user_ids:
                for graph_user_id in graph_user_ids:
                    if graph_user_id in current_permissions["users"]:
                        current_role = current_permissions["users"][graph_user_id]
                        if current_role == "OWNER":
                            owner_users_to_remove.append(graph_user_id)
                        valid_user_ids.append(graph_user_id)
                    else:
                        skipped_users.append(graph_user_id)
                        self.logger.warning(
                            f"⚠️ Skipping user {graph_user_id} - no permission found on KB {kb_id}"
                        )

            valid_team_ids = []
            skipped_teams = []
            if team_ids:
                for team_id in team_ids:
                    if team_id in current_permissions["teams"]:
                        valid_team_ids.append(team_id)
                    else:
                        skipped_teams.append(team_id)
                        self.logger.warning(f"⚠️ Skipping team {team_id} - no permission found on KB {kb_id}")

            # Check if we have any valid entities to remove
            if not valid_user_ids and not valid_team_ids:
                return {
                    "success": False,
                    "reason": "No users or teams with existing permissions found to remove",
                    "code": 404,
                    "skipped_users": skipped_users,
                    "skipped_teams": skipped_teams
                }

            # Fetch KB document to get creator information
            kb_doc = await self.graph_provider.get_document(
                document_key=kb_id,
                collection=CollectionNames.APPS.value
            )
            if not kb_doc:
                return {"success": False, "reason": "KB not found", "code": 404}

            creator_mongo_id = kb_doc.get("createdBy")
            creator_graph_key = None

            # Resolve creator's MongoDB ID to graph key
            if creator_mongo_id:
                if not bound_org_id():
                    return _no_org()
                requester = await self.graph_provider.get_user_by_user_id(user_id=requester_id, org_id=bound_org_id())
                org_id = requester.get("orgId") if requester else None
                if org_id:
                    creator_mapping = await self.graph_provider.get_graph_user_keys_by_mongo_user_ids(
                        [creator_mongo_id],
                        org_id,
                        chunk_size=1
                    )
                    creator_graph_key = creator_mapping.get(creator_mongo_id) if creator_mapping else None
                    if creator_graph_key:
                        self.logger.info(f"🔑 KB creator identified: {creator_graph_key} (Mongo ID: {creator_mongo_id})")

            # Check for owner removal restrictions
            if owner_users_to_remove:
                # Visible collections keep the creator. A hidden project
                # collection follows project members, so the first opener can
                # be removed once another owner (the project owner) remains.
                if (
                    creator_graph_key in owner_users_to_remove
                    and not _hidden_kb_follows_project_membership(kb_doc)
                ):
                    return {
                        "success": False,
                        "reason": "Cannot remove the collection creator. The creator must always retain access.",
                        "code": 403,
                        "creator": creator_graph_key
                    }

                # Non-creator owners cannot remove another owner's access
                # But the creator CAN remove other owners. Hidden project
                # collections follow project members, so the project owner
                # may drop a stale first-opener OWNER.
                if (
                    requester_key != creator_graph_key
                    and not _hidden_kb_follows_project_membership(kb_doc)
                ):
                    # Requester is NOT the creator - apply standard owner protection
                    other_owners_to_remove = [
                        owner_user_id for owner_user_id in owner_users_to_remove
                        if owner_user_id != requester_key
                    ]
                    if other_owners_to_remove:
                        return {
                            "success": False,
                            "reason": "Cannot remove other owners.",
                            "code": 403,
                            "owner_users": other_owners_to_remove
                        }

                # Count total owners in the KB
                owner_count = await self.graph_provider.count_kb_owners(kb_id)
                if owner_count <= len(owner_users_to_remove):
                    return {
                        "success": False,
                        "reason": "Cannot remove all owners from the knowledge base. At least one owner must remain.",
                        "code": 400,
                        "owner_users": owner_users_to_remove
                    }

            # Remove permissions using batch remove method for valid entities only
            result = await self.graph_provider.remove_kb_permission(
                kb_id=kb_id,
                user_ids=valid_user_ids,
                team_ids=valid_team_ids
            )

            if _mutation_succeeded(result):
                success_msg = f"✅ Permission removed successfully for {len(valid_user_ids)} users and {len(valid_team_ids)} teams"
                if skipped_users or skipped_teams:
                    success_msg += f" (skipped {len(skipped_users)} users and {len(skipped_teams)} teams without permissions)"
                self.logger.info(success_msg)


                # A revoked user keeps reading this KB until the entry
                # expires otherwise: the cache is only invalidated on
                # record-set changes, and a permission edit changes no
                # records. Rare enough that the extra DEL costs nothing.
                await notify_kb_records_changed(kb_id, scope_org=_ambient_org())
                return {
                    "success": True,
                    "userIds": valid_user_ids,
                    "teamIds": valid_team_ids,
                    "kbId": kb_id,
                }
            return self._mutation_failure(result, "remove this person's access")

        except Exception as e:
            self.logger.error(f"❌ Failed to remove KB permission: {str(e)}")
            return _failed(e, action_failed("remove this person's access"))


    async def list_kb_permissions(
        self,
        kb_id: str,
        requester_id: str,
    ) -> Optional[Dict]:
        """List all permissions for a knowledge base"""
        try:
            self.logger.info(f"🔍 Listing permissions for KB {kb_id}")
            requester_key, _, err = await self._resolve_user_and_kb_access(
                kb_id, requester_id, required_roles=["OWNER"],
                permission_denied_reason="Only owners can view the knowledge base sharing list",
            )
            if err:
                return err

            # Get all permissions
            permissions = await self.graph_provider.list_kb_permissions(kb_id)

            self.logger.info(f"✅ Found {len(permissions)} permissions for KB {kb_id}")
            return {
                "success": True,
                "permissions": permissions,
                "kbId": kb_id,
                "totalCount": len(permissions),
            }

        except Exception as e:
            self.logger.error(f"❌ Failed to list KB permissions: {str(e)}")
            return _failed(e, action_failed("load who this knowledge base is shared with"))

    async def get_kb_children(
        self,
        kb_id: str,
        user_id: str,
        page: int = 1,
        limit: int = 20,
        level: int = 1,
        search: Optional[str] = None,
        record_types: Optional[List[str]] = None,
        origins: Optional[List[str]] = None,
        connectors: Optional[List[str]] = None,
        indexing_status: Optional[List[str]] = None,
        sort_by: str = "name",
        sort_order: str = "asc",
    ) -> Dict:
        """
        Get KB root contents with pagination and filters
        """
        try:
            self.logger.info(f"🔍 Getting KB {kb_id} children with pagination (page {page}, limit {limit})")

            user_key, user_role, err = await self._resolve_user_and_kb_access(kb_id, user_id)
            if err:
                return err

            # Calculate offset
            skip = (page - 1) * limit

            # Validate sort parameters
            valid_sort_fields = ["name", "created_at", "updated_at", "size", "type"]
            if sort_by not in valid_sort_fields:
                sort_by = "name"

            if sort_order.lower() not in ["asc", "desc"]:
                sort_order = "asc"

            # Get paginated contents
            result = await self.graph_provider.get_kb_children(
                kb_id=kb_id,
                skip=skip,
                limit=limit,
                level=level,
                search=search,
                record_types=record_types,
                origins=origins,
                connectors=connectors,
                indexing_status=indexing_status,
                sort_by=sort_by,
                sort_order=sort_order,
            )

            if not result.get("success"):
                failure = _browse_failure(
                    result, "Knowledge base not found", "open this knowledge base",
                )
                if failure["code"] != 404:
                    self.logger.error(
                        "❌ Failed to get KB children: %s", result.get("reason")
                    )
                return self._error_response(failure["code"], failure["reason"])


            # Add user context
            result["userPermission"] = {
                "role": user_role,
                "canUpload": user_role in ["OWNER", "WRITER"],
                "canCreateFolders": user_role in ["OWNER", "WRITER"],
                "canEdit": user_role in ["OWNER", "WRITER"],
                "canDelete": user_role in ["OWNER", "WRITER"],
                "canManagePermissions": user_role in ["OWNER"]
            }

            result["pagination"] = _children_pagination(page, limit, result.get("totalCount", 0))

            result["filters"] = {
                "applied": {
                    k: v for k, v in {
                        "search": search,
                        "record_types": record_types,
                        "origins": origins,
                        "connectors": connectors,
                        "indexing_status": indexing_status,
                        "sort_by": sort_by,
                        "sort_order": sort_order,
                    }.items() if v is not None
                },
                "available": result.get("availableFilters", {})
            }

            self.logger.info(f"✅ KB children retrieved: {result['counts']['folders']} folders, {result['counts']['records']} records")
            return result

        except Exception as e:
            self.logger.error(
                "❌ Failed to get KB children with pagination: %s", e, exc_info=True
            )
            return _failed(e, action_failed("open this knowledge base"))

    async def get_folder_children(
        self,
        kb_id: str,
        folder_id: str,
        user_id: str,
        page: int = 1,
        limit: int = 20,
        level: int = 1,
        search: Optional[str] = None,
        record_types: Optional[List[str]] = None,
        origins: Optional[List[str]] = None,
        connectors: Optional[List[str]] = None,
        indexing_status: Optional[List[str]] = None,
        sort_by: str = "name",
        sort_order: str = "asc",
    ) -> Dict:
        """
        Get folder contents with pagination and filters
        """
        try:
            self.logger.info(f"🔍 Getting folder {folder_id} children with pagination (page {page}, limit {limit})")

            user_key, user_role, err = await self._resolve_user_and_kb_access(kb_id, user_id)
            if err:
                return err

            # Scope the folder to THIS KB before reading (the folder_id is caller-supplied;
            # without this a member of any KB could read another KB's folder contents).
            if not await self.graph_provider.validate_folder_in_kb(
                kb_id, folder_id, visibility=RecordVisibility.ALL
            ):
                self.logger.warning(f"⚠️ Folder {folder_id} not found in KB {kb_id}")
                return {"success": False, "code": 404, "reason": "Folder not found in knowledge base"}

            # Calculate offset
            skip = (page - 1) * limit

            # Validate sort parameters
            valid_sort_fields = ["name", "created_at", "updated_at", "size", "type"]
            if sort_by not in valid_sort_fields:
                sort_by = "name"

            if sort_order.lower() not in ["asc", "desc"]:
                sort_order = "asc"

            # Get paginated contents
            result = await self.graph_provider.get_folder_children(
                kb_id=kb_id,
                folder_id=folder_id,
                skip=skip,
                limit=limit,
                level=level,
                search=search,
                record_types=record_types,
                origins=origins,
                connectors=connectors,
                indexing_status=indexing_status,
                sort_by=sort_by,
                sort_order=sort_order,
            )

            if not result.get("success"):
                failure = _browse_failure(
                    result, "Folder not found", "open this folder",
                )
                if failure["code"] != 404:
                    self.logger.error(
                        "❌ Failed to get folder children: %s", result.get("reason")
                    )
                return self._error_response(failure["code"], failure["reason"])


            # Add user context
            result["userPermission"] = {
                "role": user_role,
                "canUpload": user_role in ["OWNER", "WRITER"],
                "canCreateFolders": user_role in ["OWNER", "WRITER"],
                "canEdit": user_role in ["OWNER", "WRITER"],
                "canDelete": user_role in ["OWNER", "WRITER"],
                "canManagePermissions": user_role in ["OWNER"]
            }

            result["pagination"] = _children_pagination(page, limit, result.get("totalCount", 0))

            result["filters"] = {
                "applied": {
                    k: v for k, v in {
                        "search": search,
                        "record_types": record_types,
                        "origins": origins,
                        "connectors": connectors,
                        "indexing_status": indexing_status,
                        "sort_by": sort_by,
                        "sort_order": sort_order,
                    }.items() if v is not None
                },
                "available": result.get("availableFilters", {})
            }

            # # Add breadcrumb navigation
            # result["breadcrumbs"] = await self.graph_provider.get_breadcrumb_path(
            #     kb_id=kb_id,
            #     folder_id=folder_id
            # )

            self.logger.info(f"✅ Folder children retrieved: {result['counts']['folders']} folders, {result['counts']['records']} records")
            return result

        except Exception as e:
            self.logger.error(
                "❌ Failed to get folder children with pagination: %s", e, exc_info=True
            )
            return _failed(e, action_failed("open this folder"))

    def _error_response(self, code: int, reason: str) -> Dict:
        """Create consistent error response"""
        return {
            "success": False,
            "code": code,
            "reason": reason
        }

    # Convenience methods that call the unified upload method
    async def upload_records_to_kb(
        self, kb_id: str, user_id: str, org_id: str, files: list[dict], granted_documents: Mapping[str, GrantedDocument]
    ) -> Dict:
        """Upload to KB root. ``granted_documents`` is the gateway's signed ``{record key: GrantedDocument}``."""
        return await self._upload_records(
            kb_id, user_id, org_id, files, parent_folder_id=None, granted_documents=granted_documents
        )

    async def upload_records_to_folder(
        self, kb_id: str, folder_id: str, user_id: str, org_id: str, files: list[dict], granted_documents: Mapping[str, GrantedDocument]
    ) -> Dict:
        """Upload to specific folder"""
        return await self._upload_records(
            kb_id, user_id, org_id, files, parent_folder_id=folder_id, granted_documents=granted_documents
        )

    @staticmethod
    def _ungranted_files(files: list[dict], granted: Mapping[str, GrantedDocument]) -> list[str]:
        """Files whose record key the grant does not name, or that reuse a key already used."""
        bad: list[str] = []
        used: set = set()
        for file_data in files:
            key = ((file_data or {}).get("record") or {}).get("_key")
            if not isinstance(key, str) or key not in granted or key in used:
                bad.append((file_data or {}).get("filePath") or "")
            else:
                used.add(key)
        return bad

    async def _get_storage_url(self) -> str:
        """Resolve the storage endpoint used to build upload signed-url routes."""
        try:
            endpoints = await self.config_service.get_config(config_node_constants.ENDPOINTS.value)
            return (endpoints or {}).get("storage", {}).get("endpoint", DefaultEndpoints.STORAGE_ENDPOINT.value)
        except Exception as e:
            self.logger.warning(f"Failed to resolve storage endpoint, using default: {e}")
            return DefaultEndpoints.STORAGE_ENDPOINT.value

    def _build_kb_file_record(
        self,
        kb_id: str,
        record_dict: Dict,
        file_dict: Dict,
        parent_folder_id: Optional[str],
        storage_url: str,
        uploaded_by: Optional[str] = None,
        org_id: Optional[str] = None,
        granted_documents: Mapping[str, GrantedDocument] = MappingProxyType({}),
    ) -> FileRecord:
        """Build a KB file FileRecord from the upload grant and the few descriptive fields
        taken from the (record, fileRecord) dicts in the body, then set the KB anchoring
        fields and the signed-url route the indexing consumer uses to fetch the blob."""
        key = record_dict.get("_key")
        if not org_id:
            raise ValueError("an upload record needs the caller's org")
        granted = granted_documents.get(key) if isinstance(key, str) else None
        if not granted or not granted.document_id:
            # Never build a record the gateway did not create, or point one at a storage document it did not make.
            raise ValueError("record is not named by the upload grant")
        now = get_epoch_timestamp_in_ms()
        chosen = checked_upload_fields(record_dict, file_dict, now)
        # Allowlist: the record is built from the grant, the server and the few validated fields the user chose.
        frec = FileRecord(
            id=key,
            org_id=org_id,
            record_name=chosen["name"],
            record_type=RecordType.FILE,
            external_record_id=granted.document_id,
            version=1,
            origin=OriginTypes.UPLOAD,
            connector_name=Connectors.KNOWLEDGE_BASE,
            connector_id=kb_id,
            mime_type=granted.mime_type,
            weburl=f"/record/{key}",
            created_at=now,
            updated_at=now,
            source_created_at=chosen["source_created"],
            source_updated_at=chosen["source_modified"],
            size_in_bytes=chosen["size"],
            extension=_upload_extension(granted.extension),
            is_file=True,
        )
        frec.connector_id = kb_id
        frec.external_record_group_id = kb_id
        frec.parent_external_record_id = parent_folder_id or None
        # Server-side stamp: never trust a client-supplied uploader.
        frec.uploaded_by = uploaded_by or None
        # The converter keeps a stored record's statuses, content id and flags; an
        # upload is a new, ordinary file, and any of these sent by the client
        # ("COMPLETED", a placeholder, internal, not a file) would skip its indexing.
        frec.indexing_status = ProgressStatus.QUEUED.value
        frec.extraction_status = ProgressStatus.NOT_STARTED.value
        frec.virtual_record_id = None
        frec.is_placeholder = False
        frec.is_internal = False
        frec.is_file = True
        # Node's missing-lastModified fallback reads the clock it stamps createdAtTimestamp off,
        # before the storage upload; ``now`` comes after that upload.
        received_at = _upload_time(record_dict.get("createdAtTimestamp"), now)
        frec.source_timestamp_origin = upload_origin(frec.source_created_at, received_at).value
        if storage_url and frec.external_record_id:
            frec.fetch_signed_url = (
                f"{storage_url}/api/v1/document/internal/{frec.external_record_id}/download"
            )
        return frec

    async def _resolve_upload_folders(
        self, kb_id: str, org_id: str, analysis: Dict
    ) -> tuple[Dict[str, str], List[FileRecord]]:
        """Resolve the folder hierarchy inferred from file paths: reuse existing folders,
        mint FileRecords for new ones. Returns (hierarchy_path -> folder_id, new folder records).
        Mirrors the provider's _ensure_folders_exist but assigns ids instead of writing."""
        gp = self.graph_provider
        folder_map: Dict[str, str] = {}
        new_folder_records: List[FileRecord] = []
        upload_parent_folder_id = analysis.get("parent_folder_id")
        for hierarchy_path in analysis["sorted_folder_paths"]:
            info = analysis["folder_hierarchy"][hierarchy_path]
            folder_name = info["name"]
            parent_hierarchy_path = info["parent_path"]
            if parent_hierarchy_path:
                parent_folder_id = folder_map.get(parent_hierarchy_path)
                if parent_folder_id is None:
                    raise ValueError(f"Parent folder resolution failed for path: {parent_hierarchy_path}")
            else:
                parent_folder_id = upload_parent_folder_id
            existing = await gp.find_folder_by_name_in_parent(
                kb_id=kb_id, folder_name=folder_name, parent_folder_id=parent_folder_id
            )
            if existing:
                folder_map[hierarchy_path] = existing.get("_key") or existing.get("id", "")
            else:
                new_id = str(uuid.uuid4())
                folder_map[hierarchy_path] = new_id
                new_folder_records.append(
                    self._build_kb_folder_record(kb_id, new_id, folder_name, org_id, parent_folder_id)
                )
        return folder_map, new_folder_records

    async def _build_upload_file_records(
        self,
        kb_id: str,
        files: List[Dict],
        analysis: Dict,
        storage_url: str,
        user_id: Optional[str] = None,
        org_id: Optional[str] = None,
        granted_documents: Mapping[str, GrantedDocument] = MappingProxyType({}),
    ) -> tuple[List[FileRecord], List[Dict], List[str]]:
        """Build file FileRecords, deduplicating by name per destination folder (mirrors
        the provider's _create_files_batch skip logic). Returns (records, skipped, failed)."""
        gp = self.graph_provider
        upload_parent_folder_id = analysis.get("parent_folder_id")
        file_records: List[FileRecord] = []
        skipped_files: List[Dict] = []
        failed_files: List[str] = []

        # Group files by destination parent (None => KB root) for per-parent dedup.
        by_parent: Dict[Optional[str], List[Dict]] = {}
        for index, file_data in enumerate(files):
            dest = analysis["file_destinations"].get(index, {})
            if dest.get("type") == "folder":
                parent_id = dest.get("folder_id")
                if not parent_id:
                    failed_files.append(file_data.get("filePath", ""))
                    continue
            else:
                parent_id = upload_parent_folder_id
            by_parent.setdefault(parent_id, []).append(file_data)

        for parent_id, group in by_parent.items():
            existing_name_mime = await gp._fetch_existing_file_names_in_parent(
                kb_id=kb_id, parent_folder_id=parent_id
            )
            seen: set = set()
            for file_data in group:
                file_rec = file_data.get("fileRecord") or {}
                record = file_data.get("record") or {}
                file_name = gp._normalize_name(
                    checked_upload_fields(record, file_rec, get_epoch_timestamp_in_ms())["name"]
                ) or ""
                granted = granted_documents.get(record.get("_key"))
                mime_type = granted.mime_type if granted else self._file_mime_type(record, file_rec)
                key = (file_name.lower(), str(mime_type or ""))
                variants = gp._normalized_name_variants_lower(file_name)
                conflict = any((v, str(mime_type or "")) in existing_name_mime for v in variants) or key in seen
                if conflict:
                    skipped_files.append({
                        "filePath": file_data.get("filePath", ""),
                        "recordKey": record.get("_key"),
                        "name": file_name,
                        "reason": "DUPLICATE_NAME",
                    })
                    continue
                seen.add(key)
                file_rec["name"] = file_name
                if "recordName" not in record:
                    record["recordName"] = file_name
                file_records.append(
                    self._build_kb_file_record(
                        kb_id, record, file_rec, parent_id, storage_url, uploaded_by=user_id,
                        org_id=org_id, granted_documents=granted_documents,
                    )
                )
        return file_records, skipped_files, failed_files

    @staticmethod
    def _uploader(user: dict | None) -> SourcePerson | None:
        """The validated uploader as the records' creator. By email: platform users
        have no source id on the KB app, and the people step resolves members by email."""
        email = (user or {}).get("email")
        return SourcePerson(email=email, display_name=user.get("fullName") or None) if email else None

    async def _keep_creator(self, record: FileRecord) -> FileRecord:
        """Name the record's existing creator again before an update: a reloaded
        record carries none, and the people step would drop the creator's edge."""
        for person in await self.graph_provider.get_record_people(record.id, record.org_id):
            if person.get("email"):
                record.created_by = SourcePerson(email=person["email"], display_name=person.get("name"))
                break
        return record

    async def _upload_records(
        self, kb_id: str, user_id: str, org_id: str, files: list[dict], parent_folder_id: Optional[str],
        granted_documents: Mapping[str, GrantedDocument],
    ) -> Dict:
        """Create uploaded files (and any inferred folders) through the shared processor.

        Reuses the provider's read-only helpers for validation, path→folder analysis
        and duplicate-name detection, then issues a single on_new_records call (folders
        first so PARENT_CHILD parents exist, then files) — one transaction. Folders are
        created COMPLETED with no event; files emit newRecord (with signedUrlRoute) for
        indexing. The processor publishes the events, so the router publishes nothing.
        """
        gp = self.graph_provider
        upload_type = "folder" if parent_folder_id else "KB root"
        try:
            if (ungranted := self._ungranted_files(files, granted_documents)):
                self.logger.warning(
                    f"Upload to KB {kb_id} refused: {len(ungranted)} file(s) are not named by the upload grant"
                )
                return {"success": False, "code": 403, "reason": "Upload is not authorised"}
            requested_keys = [(f.get("record") or {}).get("_key") for f in files]
            # A file with no usable name fails on its own; the rest of the batch goes ahead.
            unusable: list[str] = []
            usable: list[dict] = []
            now = get_epoch_timestamp_in_ms()
            for file_data in files:
                try:
                    checked_upload_fields(file_data.get("record") or {}, file_data.get("fileRecord") or {}, now)
                    usable.append(file_data)
                except UnusableUploadError:
                    unusable.append(file_data.get("filePath") or "")
            if files and not usable:
                return {"success": False, "code": 400, "reason": "None of the files in this upload has a usable name"}
            files = usable
            validation = await gp._validate_upload_context(
                kb_id=kb_id, user_id=user_id, org_id=org_id, parent_folder_id=parent_folder_id
            )
            if not validation.get("valid"):
                return self._validation_failure(validation, "upload these files")
            if (deleting := await self._refuse_if_deleting(kb_id)):
                return deleting

            if any(upload_path_has_invalid_segment(f.get("filePath", "")) for f in files):
                return {"success": False, "code": 400, "reason": UPLOAD_PATH_SEGMENT_REASON}

            added_levels = max((folder_levels_in_path(f.get("filePath", "")) for f in files), default=0)
            if await self._exceeds_folder_depth(parent_folder_id, added_levels):
                return {"success": False, "code": 400, "reason": FOLDER_DEPTH_LIMIT_REASON}

            analysis = gp._analyze_upload_structure(files, validation)
            storage_url = await self._get_storage_url()

            # Held from the name reads to the commit, so a concurrent upload of the same
            # name sees this one's records and is skipped as a duplicate.
            async with _upload_lock(kb_id):
                folder_map, new_folder_records = await self._resolve_upload_folders(kb_id, org_id, analysis)
                gp._populate_file_destinations(analysis, folder_map)

                file_records, skipped_files, failed_files = await self._build_upload_file_records(
                    kb_id, files, analysis, storage_url, user_id=user_id,
                    org_id=org_id, granted_documents=granted_documents,
                )

                entities = [(fr, []) for fr in new_folder_records] + [(fr, []) for fr in file_records]
                uploader = self._uploader(validation.get("user"))
                for fr, _ in entities:
                    fr.created_by = uploader
                if entities:
                    processor = await self.processor_for_kb(kb_id)
                    await processor.on_new_records(entities)

            # Two files in one upload can share a path, so the gateway matches outcomes by record key.
            answered = {fr.id for fr in file_records} | {entry.get("recordKey") for entry in skipped_files}
            failed_record_keys = [k for k in requested_keys if k not in answered]
            result = {
                "total_created": len(file_records),
                "folders_created": len(new_folder_records),
                "failed_files": [*unusable, *failed_files],
                "skipped_files": skipped_files,
            }
            return {
                "success": True,
                "message": gp._generate_upload_message(result, upload_type),
                "totalCreated": len(file_records),
                "foldersCreated": len(new_folder_records),
                "createdFolders": [{"id": fr.id} for fr in new_folder_records],
                "failedFiles": [*unusable, *failed_files],
                "failedRecordKeys": failed_record_keys,
                "skippedFiles": skipped_files,
                "kbId": kb_id,
                "parentFolderId": parent_folder_id,
            }
        except Exception as e:
            self.logger.error(f"❌ Upload records failed: {str(e)}", exc_info=True)
            return _failed(e, action_failed("upload these files"))

    async def validate_folder_for_upload(self, kb_id: str, folder_id: str, user_id: str, org_id: str) -> Dict:
        """Validate that a folder exists and belongs to the KB before upload."""
        result = await self.graph_provider.validate_folder_for_upload(
            kb_id=kb_id,
            folder_id=folder_id,
            user_id=user_id,
            org_id=org_id,
        )
        if isinstance(result, dict) and not result.get("valid"):
            return self._validation_failure(result, "upload to this folder")
        if (deleting := await self._refuse_if_deleting(kb_id)):
            return {**deleting, "valid": False}
        return result

    async def move_record(
        self,
        kb_id: str,
        record_id: str,
        new_parent_id: Optional[str],
        user_id: str,
    ) -> Dict:
        """
        Move a record (file or folder) to a new location within the same KB.

        Args:
            kb_id:          The knowledge base ID.
            record_id:      The record to move (_key in RECORDS collection).
            new_parent_id:  Target folder ID, or None to move to KB root.
            user_id:        The requesting user's external userId.

        Returns:
            Dict with success/failure details.
        """
        # Normalise: treat empty string the same as None (= move to KB root)
        new_parent_id = new_parent_id or None
        txn_id: Optional[str] = None

        try:
            destination = "KB root" if new_parent_id is None else f"folder {new_parent_id}"
            self.logger.info(f"🚀 Moving record {record_id} → {destination} in KB {kb_id}")

            # ── 1. Resolve user + KB access ──────────────────────────────────
            user_key, user_role, err = await self._resolve_user_and_kb_access(
                kb_id, user_id, required_roles=["OWNER", "WRITER"],
                for_write=True,
            )
            if err:
                return err

            self.logger.info(f"User role: {user_role}")

            # ── 3. Verify record belongs to this KB ──────────────────────────
            kb_context = await self.graph_provider._get_kb_context_for_record(record_id)
            if not kb_context or kb_context.get("kb_id") != kb_id:
                return {
                    "success": False,
                    "code": 404,
                    "reason": "The record was not found in this knowledge base.",
                }
            self.logger.info(f"KB context: {kb_context}")

            # ── 4. Get current parent via NODE_RELATIONS ───────────────────
            parent_info = await self.graph_provider.get_record_parent_info(record_id)
            self.logger.info(f"Parent info: {parent_info}")
            # parent_info = {"parentId": str, "parentType": "record"|"recordGroup", "edgeKey": str} | None
            # None  →  record is already at KB root (no PARENT_CHILD edge exists)
            current_parent_id = parent_info.get("id") if parent_info else None
            self.logger.info(f"Current parent id: {current_parent_id}")
            self.logger.info(
                f"📍 Record {record_id} current parent: {current_parent_id or 'KB root'}"
            )

            # ── 5. Validate target folder (if not moving to root) ────────────
            # Before the no-op answer, so a folder in the trash is refused the same
            # way whether or not the item is already in it.
            if new_parent_id is not None and not await self.graph_provider.validate_folder_in_kb(
                kb_id, new_parent_id
            ):
                return await self._destination_folder_refusal(
                    kb_id,
                    new_parent_id,
                    MOVE_INTO_ACTION,
                    f"Target folder {new_parent_id} not found in KB {kb_id}",
                )

            # ── 6. No-op check ───────────────────────────────────────────────
            if new_parent_id == current_parent_id:
                self.logger.info(f"↩️  Record {record_id} already at {destination}, skipping")
                return {
                    "success": True,
                    "message": "Record is already in the requested location",
                    "recordId": record_id,
                    "newParentId": new_parent_id,
                }

            if new_parent_id is not None:
                # Circular-reference guard (only relevant when moving a folder)
                if new_parent_id == record_id:
                    return {"success": False, "code": 400, "reason": "Cannot move a folder into itself"}

                record_is_folder = await self.graph_provider.is_record_folder(record_id)
                if record_is_folder:
                    is_circular = await self.graph_provider.is_record_descendant_of(
                        record_id=new_parent_id,
                        ancestor_id=record_id,
                    )
                    if is_circular:
                        return {
                            "success": False,
                            "code": 400,
                            "reason": "Cannot move a folder into one of its own sub-folders (circular reference)",
                        }
                    subtree_height = await self.graph_provider.get_folder_subtree_height(
                        record_id, folder_mime_types=FOLDER_MIME_TYPES
                    )
                    if await self._exceeds_folder_depth(new_parent_id, 1 + subtree_height):
                        return {"success": False, "code": 400, "reason": FOLDER_DEPTH_LIMIT_REASON}

            # ── 6.5. Check for destination sibling name conflicts ────────────
            # Load the record's name and determine if it's a folder or file
            moving_record = await self.graph_provider.get_document(record_id, "records")
            if not moving_record:
                return {
                    "success": False,
                    "code": 404,
                    "reason": f"Record {record_id} not found",
                }
            
            record_name = moving_record.get("recordName", "")
            is_folder = await self.graph_provider.is_record_folder(record_id)
            
            if is_folder:
                # Check for folder name conflict in destination
                conflict_err = await self._assert_no_folder_sibling_conflict(
                    kb_id=kb_id,
                    parent_folder_id=new_parent_id,
                    folder_name=record_name,
                    exclude_record_id=record_id,
                )
                if conflict_err:
                    return conflict_err
            else:
                # Check for file name conflict in destination
                file_doc = await self.graph_provider.get_document(record_id, "files")
                if file_doc and file_doc.get("isFile"):
                    mime_type = self._file_mime_type(moving_record, file_doc)
                    conflict_err = await self._assert_no_file_sibling_conflict(
                        kb_id=kb_id,
                        parent_folder_id=new_parent_id,
                        file_name=record_name,
                        mime_type=mime_type,
                        exclude_record_id=record_id,
                    )
                    if conflict_err:
                        return conflict_err

            # ── 7. Move through the shared processor ─────────────────────────
            # Validation above stays here. The processor refreshes the apps anchor,
            # then re-points the PARENT_CHILD edge by _key and updates externalParentId
            # via the re-upserted record in one write, so a move that fails leaves the
            # item where it was. It emits no reindex event for a pure move.
            record = await self.graph_provider.get_file_record_by_id(record_id)
            if not record:
                return {
                    "success": False,
                    "code": 404,
                    "reason": f"Record {record_id} not found",
                }
            old_external_id = record.external_record_id
            record.parent_external_record_id = new_parent_id  # None => KB root (no edge)
            processor = await self.processor_for_kb(kb_id)
            await processor.on_records_moved([(old_external_id, await self._keep_creator(record), [])])

            self.logger.info(f"✅ Record {record_id} moved → {destination}")
            return {
                "success": True,
                "recordId": record_id,
                "kbId": kb_id,
                "newParentId": new_parent_id,
                "previousParentId": current_parent_id,
            }

        except MoveDestinationMissing:
            # The target folder was deleted or put in the trash after step 6 found it;
            # nothing was moved. The write cannot say which, so it is looked up again.
            return await self._destination_folder_refusal(
                kb_id,
                new_parent_id,
                MOVE_INTO_ACTION,
                f"Target folder {new_parent_id} not found in KB {kb_id}",
            )
        except Exception as e:
            self.logger.error(
                f"❌ move_record failed: record={record_id} target={new_parent_id!r} "
                f"kb={kb_id} — {str(e)}",
                exc_info=True,
            )
            if txn_id is not None:
                try:
                    await self.graph_provider.rollback_transaction(txn_id)
                    self.logger.info("🔄 Transaction rolled back")
                except Exception as rb_err:
                    self.logger.warning(f"Rollback failed: {rb_err}")
            return _failed(e, action_failed("move this file"))
