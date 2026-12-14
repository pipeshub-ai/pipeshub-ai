"""Directory sync: index a directory the server itself owns (the base of the Local Repository connector).

One connector instance crawls one root that the server chooses; the root is never taken from the client.

Incremental sync compares a stored manifest of ``(path, mtime_ns, size, sha256)``
with a fresh walk. Only files whose mtime or size moved are re-hashed, and only
a changed hash becomes a record update. A path missing from the walk is deleted.
Filesystem watching is not implemented: a scheduled rescan is cheap with the manifest.
"""

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import unicodedata
import uuid
from collections.abc import AsyncGenerator
from logging import Logger
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config import file_types
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AppGroups,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.record_pages import iter_record_pages
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.interfaces.connector.apps import App
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOperator,
    FilterOptionsResponse,
    IndexingFilterKey,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.local_folder import scan
from app.core.org_context import spawn_in_request
from app.models.entities import (
    AppUser,
    CodeFileRecord,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    User,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.modules.parsers.code_parser.file_role import (
    is_sensitive_path,
    should_index_code_file,
)
from app.modules.parsers.code_parser.lang_config import (
    config_for_extension,
    detect_language,
)
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.utils.error_class import log_failure
from app.utils.time_conversion import get_epoch_timestamp_in_ms

IGNORE_KEY = "ignore_patterns"
GITIGNORE_KEY = "respect_gitignore"
MAX_MB_KEY = "max_file_size_mb"
PRUNE_PAGE = 500
# Office/PDF files are zip or compressed streams with NUL bytes; the normal parsers read them by mime type.
# The legacy OLE formats have a parser branch in app/events/events.py too (DOC, XLS, PPT).
DOCUMENT_MIMES = {
    m.value for m in (MimeTypes.PDF, MimeTypes.DOCX, MimeTypes.XLSX, MimeTypes.PPTX,
                      MimeTypes.DOC, MimeTypes.XLS, MimeTypes.PPT)
}
CHUNK = 256 * 1024


def _cfg(sync_cfg: Any, key: str, default: Any = None) -> Any:  # noqa: ANN401
    """Read a sync value from the flat, ``values`` or ``customValues`` config shapes."""
    if not isinstance(sync_cfg, dict):
        return default
    for src in (sync_cfg, sync_cfg.get("values"), sync_cfg.get("customValues")):
        if isinstance(src, dict) and src.get(key) not in (None, ""):
            return src[key]
    return default


def _decode_rows(raw: object) -> list:
    """The manifest rows of a sync point: a JSON string (current), or the list of lists an earlier version wrote."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    return raw if isinstance(raw, list) else []


def _as_bool(raw: Any, default: bool) -> bool:  # noqa: ANN401, FBT001
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return default


def _patterns(raw: Any) -> list[str]:  # noqa: ANN401
    if isinstance(raw, list):
        raw = "\n".join(str(x) for x in raw)
    return [p.strip() for p in str(raw or "").replace(",", "\n").splitlines() if p.strip()]


def external_id(rel: str) -> str:
    """Immutable id of a file or directory: its root-relative path, NFC-normalised (macOS gives NFD)."""
    return unicodedata.normalize("NFC", rel)


#: The entry of the ``unconfirmed`` marker that says every file left out is unconfirmed, including the ones this sync did not classify (an
#: unchanged file is not decided again): written while no sync that could list has ended the unknown state of an older sync point. The empty
#: string: no path can be it (a path has a name), unlike any file a repository may hold.
UNKNOWN = ""

#: The row of a left-out file whose read failed after its row was dropped to be decided again: it stays a left-out row (no hash), with a stamp
#: no file has, so that the next sync reads the file instead of finding it unchanged.
UNDECIDED: tuple[int, int, str] = (-1, -1, "")


class HeadUnreadable(OSError):
    """The start of a file a rule needed to read could not be read: the file is neither kept nor left out, and the sync decides it again later."""


def _mime(name: str, ext: str | None) -> str:
    if ext is None:
        return MimeTypes.PLAIN_TEXT.value
    registered = file_types.mime_for_extension(ext)
    if registered is not None:  # the registry decides a type it names, before any OS guess
        return registered
    named = MimeTypes.__members__.get(ext.upper())
    if named is not None:
        return named.value
    guessed, _ = mimetypes.guess_type(name)
    return guessed or MimeTypes.PLAIN_TEXT.value


def _ancestors(rel: str) -> list[str]:
    parts = rel.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _reader(record_type: str, mime: str | None, ext: str | None, name: str) -> tuple[str, object] | None:
    """What reads a stored or new record: its type and the in-process reader its labels select, None when the gate refuses it."""
    is_code = record_type == RecordType.CODE_FILE.value
    gate = file_types.gate_decision(
        mime=mime, extension=ext, record_name=name, is_code_file=is_code, code_file_extension=ext if is_code else None,
    )
    if not gate.supported:
        return None
    dispatch = file_types.labels_route(ext, mime, record_name=name)
    return record_type, dispatch.route if dispatch else None


def _ext_allowed(rel: str, sync_filters: FilterCollection) -> bool:
    flt = sync_filters.get(SyncFilterKey.FILE_EXTENSIONS)
    if flt is None or flt.is_empty() or not isinstance(flt.value, list):
        return True
    ext = rel.rsplit(".", 1)[-1].lower() if "." in rel.rsplit("/", 1)[-1] else None
    wanted = {e.lower().lstrip(".") for e in flt.value}
    op = flt.get_operator()
    op = op.value if hasattr(op, "value") else str(op)
    if op == FilterOperator.IN:
        return ext in wanted
    if op == FilterOperator.NOT_IN:
        return ext not in wanted
    return True


class FolderApp(App):
    def __init__(self, connector_id: str, connector: Connectors = Connectors.LOCAL_REPO) -> None:
        super().__init__(connector, AppGroups.LOCAL_STORAGE, connector_id)


class FolderConnector(BaseConnector):
    """The walk, ignore rules, manifest reconcile, deletes, records and content read-back for one root directory.

    Not registered as a connector of its own: a root must be chosen by the server (``_resolve_root``), never by a client, and the only
    subclass is the Local Repository connector, whose root is the server's mirror of the files a person pushed.
    """
    MAX_LINKS = 1  # hard links a file may have: one, unless the root is the server's own
    DEFAULT_MAX_MB = 5  # the largest file read when the config sets no ``max_file_size_mb``; a lower setting always applies
    CONNECTOR = Connectors.LOCAL_REPO
    FILTER_KEY = "localrepository"
    DEFAULT_IGNORES = scan.DEFAULT_IGNORES
    _sync_incomplete = False

    def __init__(
        self,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
    ) -> None:
        super().__init__(
            FolderApp(connector_id, self.CONNECTOR), logger, data_entities_processor, data_store_provider,
            config_service, connector_id, scope, created_by,
        )
        self.connector_name = self.CONNECTOR
        self.repo_name: str | None = None   # shown as the repository name when the whole root is one repository
        self.web_base = ""
        self.connector_id = connector_id
        self.root: Path | None = None
        self.user_patterns: list[str] = []
        self.use_gitignore = True
        self.max_bytes = scan.DEFAULT_MAX_FILE_BYTES
        self.batch_size = 50
        self.record_sync_point = SyncPoint(
            connector_id=connector_id,
            org_id=data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=data_store_provider,
        )

    # ------------------------------------------------------------- config
    async def _load_config(self) -> None:
        """Re-read config; raises ``scan.PathRefused`` if the root is not an allowed one."""
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
        sync_cfg = (config or {}).get("sync", {}) or {}
        # The allow-list comes from the environment on every load, never from stored config.
        self.web_base = ""
        self.root = await asyncio.to_thread(self._resolve_root, sync_cfg)  # a subclass may take a lock or read the disk: not on the shared loop
        self.web_base = self.web_base or f"file://{self.root}"
        self.user_patterns = _patterns(_cfg(sync_cfg, IGNORE_KEY, ""))
        self.use_gitignore = _as_bool(_cfg(sync_cfg, GITIGNORE_KEY, True), True)
        try:
            mb = float(_cfg(sync_cfg, MAX_MB_KEY, self.DEFAULT_MAX_MB))
        except (TypeError, ValueError):
            mb = self.DEFAULT_MAX_MB
        self.max_bytes = int(max(1, min(mb, 100)) * 1024 * 1024)
        try:
            self.batch_size = max(1, int(_cfg(sync_cfg, "batchSize", _cfg(sync_cfg, "batch_size", 50))))
        except (TypeError, ValueError):
            self.batch_size = 50

    def _resolve_root(self, sync_cfg: Any) -> Path:  # noqa: ANN401
        raise NotImplementedError

    async def init(self) -> bool:
        try:
            await self._load_config()
        except scan.PathRefused as exc:
            # Saving config before choosing a folder is normal; sync reports it.
            self._log_failure("local_folder.no_usable_root", exc, logging.INFO)
        except Exception as exc:
            self._log_failure("local_folder.init_failed", exc, logging.ERROR)
            return False
        return True

    def _log_failure(self, event: str, exc: BaseException, level: int, **fields: object) -> None:
        """One failure line with the class and the ids in fields: no error text (a path or a driver's message names the org and the user, or echoes a query)."""
        log_failure(self.logger, event, exc, include_error_text=False, level=level, stacklevel=2, **fields)

    async def test_connection_and_access(self) -> bool:
        try:
            await self._load_config()
            return bool(self.root and os.access(self.root, os.R_OK | os.X_OK))
        except scan.PathRefused as exc:
            self._log_failure("local_folder.root_refused", exc, logging.WARNING)
            return False

    async def get_signed_url(self, record: Record) -> str | None:
        return None

    # --------------------------------------------------------- builders
    def _group_id(self) -> str:
        return f"folder:{self.connector_id}"

    def _repo_of(self, rel: str) -> str | None:
        """The git repository (a directory holding ``.git``, relative to the root; "" is the root itself) a path lives in, if any."""
        best = None
        for repo in getattr(self, "_repos", ()):
            if (repo == "" or rel.startswith(repo + "/")) and (best is None or len(repo) > len(best)):
                best = repo
        return best

    def _repo_group_id(self, repo: str) -> str:
        # The suffix is what the code-graph tools list repositories by (see agents/actions/code_graph/repos.py)
        return f"{self._group_id()}:{repo or '.'}-code-repository"

    def _find_repos(self, entries: list[scan.Entry]) -> tuple[str, ...]:
        candidates = {""} | {d for e in entries for d in _ancestors(e.rel)}
        return tuple(sorted(d for d in candidates if os.path.exists(os.path.join(self.root, d, ".git"))))

    def _common(self, rel: str, name: str) -> dict[str, Any]:
        parent = _ancestors(rel)[-1] if "/" in rel else None
        now = get_epoch_timestamp_in_ms()
        return dict(  # noqa: C408
            id=str(uuid.uuid4()),
            org_id=self.data_entities_processor.org_id,
            record_name=name,
            external_record_id=external_id(rel),
            version=0,
            origin=OriginTypes.CONNECTOR,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            record_group_type=RecordGroupType.DRIVE,
            external_record_group_id=self._group_id(),
            parent_external_record_id=external_id(parent) if parent else None,
            parent_record_type=RecordType.FILE if parent else None,
            created_at=now,
            updated_at=now,
            weburl=f"{self.web_base}/{rel}",
            hide_weburl=True,
        )

    def _folder_record(self, rel: str) -> FileRecord:
        return FileRecord(
            **self._common(rel, rel.rsplit("/", 1)[-1]),
            record_type=RecordType.FILE, is_file=False, is_internal=True,
            mime_type=MimeTypes.FOLDER.value, preview_renderable=False,
            external_revision_id=None, size_in_bytes=0, path=rel,
        )

    def _file_record(
        self, entry: scan.Entry, sha: str, manual_only: bool  # noqa: FBT001
    ) -> Record | None:
        name = entry.rel.rsplit("/", 1)[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else None
        mtime_ms = entry.mtime_ns // 1_000_000
        common = self._common(entry.rel, name)
        common.update(
            external_revision_id=sha, mime_type=_mime(name, ext),
            source_updated_at=mtime_ms, source_created_at=mtime_ms,
            size_in_bytes=entry.size,
        )
        language = detect_language(name)
        if language:
            ok, role = self._may_index_code(entry, name)
            if not ok and config_for_extension(ext):
                return None
            if not ok:
                # Source with no grammar that the code rule leaves out (a vendored tree): it keeps the plain
                # record it always had, read as text.
                language = None
        if language:
            rec: Record = CodeFileRecord(
                **common, record_type=RecordType.CODE_FILE, extension=ext, language=language,
                file_role=role.value, file_path=entry.rel, file_hash=sha, preview_renderable=True,
            )
            repo = self._repo_of(entry.rel)
            if repo is not None:      # code in a git repository is filed under the repository's own group
                rec.external_record_group_id = self._repo_group_id(repo)
                if rec.parent_external_record_id is None:
                    # No folder above it to be listed under, and the repository's group is no browse row: list it in the root group too.
                    rec.shared_with_me_record_group_ids = [self._group_id()]
                    rec.shared_groups_complete = True
        else:
            rec = FileRecord(
                **common, record_type=RecordType.FILE, is_file=True, extension=ext,
                path=entry.rel, sha256_hash=sha, preview_renderable=True,
            )
        if manual_only:
            rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        return rec

    async def _owner_and_group(self) -> None:
        raw = await self.data_entities_processor.get_user_by_user_id(
            user_id=self.created_by, org_id=self.data_entities_processor.org_id
        )
        if raw is None:
            raise HTTPException(HttpStatusCode.BAD_REQUEST.value, "Folder owner could not be resolved")
        user = raw if isinstance(raw, User) else User.from_arango_user(raw)
        await self.data_entities_processor.on_new_app_users([AppUser(
            app_name=self.connector_name, connector_id=self.connector_id, source_user_id=user.id,
            org_id=user.org_id or self.data_entities_processor.org_id, email=user.email,
            full_name=user.full_name or user.email,
            is_active=user.is_active if user.is_active is not None else True,
        )])
        # Container rule: one record group per root, owned by the user who configured it.
        group = RecordGroup(
            org_id=self.data_entities_processor.org_id, name=self.repo_name or self.root.name or str(self.root),
            external_group_id=self._group_id(), connector_name=self.connector_name,
            connector_id=self.connector_id, group_type=RecordGroupType.DRIVE,
            web_url=self.web_base, inherit_permissions=False,
        )
        owner = Permission(email=user.email, type=PermissionType.OWNER, entity_type=EntityType.USER)
        self._owner_permission = owner
        await self.data_entities_processor.on_new_record_groups([(group, [owner])])

    async def _access_only_repo_groups(self, group_ids: list[str]) -> set[str]:
        """The repository groups that carry access only. A group that exists is left as it is: it becomes access only when the browse migration
        has listed its top-level code files in the root group, and a sync that set it earlier would hide the files that sync skips as
        unchanged, while one that cleared it would undo the migration. A group this sync creates has no earlier files, so it is access only
        from the start."""
        flagged: set[str] = set()
        async with self.data_store_provider.transaction() as tx:
            for group_id in group_ids:
                existing = await tx.get_record_group_by_external_id(connector_id=self.connector_id, external_id=group_id)
                if existing is None or existing.access_only:
                    flagged.add(group_id)
        return flagged

    async def _repo_groups(self, repos: tuple[str, ...]) -> None:
        """One record group per git repository, owned like the root group: its code files are what the code graph is built from."""
        access_only = await self._access_only_repo_groups([self._repo_group_id(repo) for repo in repos])
        groups = [(RecordGroup(
            org_id=self.data_entities_processor.org_id, name=repo or self.repo_name or self.root.name or str(self.root),
            external_group_id=self._repo_group_id(repo), connector_name=self.connector_name, connector_id=self.connector_id,
            # The same single grant as the root group (the creator), so the repository is never reachable by more people. It is not a child of the
            # root group: a code repository with a parent is named after that parent.
            # It carries the code graph's grouping only, never a browse row: its files are listed in the folder tree under the root group,
            # so a repository does not show up as a second folder of the same name.
            group_type=RecordGroupType.DRIVE, web_url=f"{self.web_base}/{repo}".rstrip("/"), inherit_permissions=False,
            access_only=self._repo_group_id(repo) in access_only,
        ), [self._owner_permission]) for repo in repos]
        if groups:
            await self.data_entities_processor.on_new_record_groups(groups)

    # ------------------------------------------------------------- sync
    def _sync_key(self) -> str:
        return generate_record_sync_point_key(RecordType.FILE.value, "folder", self.connector_id)

    def _list_entries(self, sync_filters: FilterCollection, skipped: dict[str, str] | None = None) -> list[scan.Entry]:
        """The files this sync is about (blocking; run in a thread): the walk of the root, less what the extension filter leaves out. With
        ``skipped``, the files only a ``.gitignore`` leaves out are put there with their reason, to be reported and not indexed."""
        return [e for e in scan.walk(self.root, self.user_patterns, self.max_bytes, self.use_gitignore, self.DEFAULT_IGNORES, self.MAX_LINKS,
                                     skipped=skipped)
                if _ext_allowed(e.rel, sync_filters)]

    def _open_fd(self, rel: str) -> int:
        """An open descriptor of the file at ``rel`` (``scan.PathRefused`` when it cannot be read); a connector that does not read a tree overrides it."""
        return scan.safe_open(self.root, rel, self.MAX_LINKS)

    def _open_for_reading(self, rel: str) -> int:
        """The descriptor a content read gets."""
        return self._open_fd(rel)

    def _stream_info(self, fd: int) -> tuple[Any, dict[str, str]]:
        """For a content read just opened as ``fd``: something with ``update(bytes)`` and ``finish()`` that checks the read as it goes (``finish`` raises when
        the bytes are not the right ones), or None, and headers that let the receiver check it too (a length and a digest). A connector that holds a
        record of what a file must contain overrides it."""
        return None, {}

    def _force_reindex(self, rel: str) -> bool:
        """Whether this file's record is sent again even though nothing about the file changed (its stored bytes were made again, say)."""
        return False

    async def _before_delete(self) -> None:
        """Called before the sync retires any record; raising stops the sync with nothing deleted (a connector that reads a snapshot checks its lease)."""

    def _inspect(self, entry: scan.Entry) -> tuple[str, bool]:
        """sha256 of the file and whether it looks binary (blocking; run in a thread)."""
        fd = self._open_fd(entry.rel)
        try:
            binary = scan.looks_binary(fd)
        except BaseException:
            os.close(fd)
            raise
        return scan.sha256_fd(fd), binary

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that could not name the records it held back for unreadable files has not read everything, so it unlinks nothing."""
        return FullSyncCoverage(complete=not self._sync_incomplete)

    async def run_sync(self) -> None:
        self._sync_incomplete = False
        try:
            await self._load_config()
        except scan.PathRefused as exc:
            self._log_failure("local_folder.sync_refused", exc, logging.ERROR)
            raise ValueError(f"Folder: {exc}. Choose one of the allowed folders in the connector settings.") from exc
        sync_filters, indexing_filters = await load_connector_filters(
            self.config_service, self.FILTER_KEY, self.connector_id, self.logger
        )
        manual_only = indexing_filters.is_enabled(IndexingFilterKey.ENABLE_MANUAL_SYNC, default=False)
        await self._owner_and_group()

        point = await self.record_sync_point.read_sync_point(self._sync_key())
        # Rows, not a dict: a sync point update merges nested objects and would never drop a key.
        prev = {r[0]: (r[1], r[2], r[3]) for r in _decode_rows(point.get("files"))}
        prev_dirs = set(point.get("dirs") or [])
        # The files left out whose old record no sync has ruled out yet, with why (a JSON string, like ``files``): a sync that cannot list the stored
        # records, or whose delete or prune failed, withholds them. A sync point written before this field existed says nothing either way, so
        # every file left out is unconfirmed until a sync can list.
        unconfirmed_known = "unconfirmed" in point
        try:
            unconfirmed: dict[str, str] = dict(json.loads(point.get("unconfirmed") or "{}"))
        except (TypeError, ValueError):
            unconfirmed, unconfirmed_known = {}, False
        # The unknown state outlives a sync that classifies nothing: it is written back as the ``UNKNOWN`` entry until a sync that can list ends it.
        if UNKNOWN in unconfirmed:
            unconfirmed.pop(UNKNOWN)
            unconfirmed_known = False
        if point.get("root") != self._root_identity():
            # A different root (or a sync point from before roots were recorded): the manifest is not about this tree.
            prev, prev_dirs, unconfirmed, unconfirmed_known = {}, set(), {}, True
        kinds: dict[str, tuple[str, str | None]] = {}
        stored = await self._stored_ids(kinds)
        decided_before = {r: v for r, v in prev.items() if not v[2]}  # the rows of the files left out, kept to be put back when a file cannot be read
        if stored is not None and not unconfirmed_known:
            # No sync that could list has ruled out the rows with no hash (a sync point from before the marker, or one still unknown): they are
            # decided again, once, so a file left out by its content is classified, its record pruned and the exclusion reported and kept.
            prev = {r: v for r, v in prev.items() if v[2]}
        candidates = await asyncio.to_thread(self._refile_candidates, prev, kinds) if stored is not None else set()
        if stored is not None:
            # Records lost from the store (purge, restore) are rewritten even when the file is unchanged.
            prev = {k: v for k, v in prev.items() if not v[2] or external_id(k) in stored}
            prev_dirs = {d for d in prev_dirs if external_id(d) in stored}
        started = get_epoch_timestamp_in_ms()

        gitignored: dict[str, str] = {}  # files only a .gitignore leaves out: reported (_left_out), never indexed
        await asyncio.to_thread(self._assert_root_present)
        entries = await asyncio.to_thread(self._list_entries, sync_filters, gitignored)
        await asyncio.to_thread(self._assert_root_present)  # a root that went during the walk read as an empty tree: nothing is reconciled against it
        for rel, why in gitignored.items():
            self._left_out(rel, why)
        self._repos = await asyncio.to_thread(self._find_repos, entries)
        await self._repo_groups(self._repos)
        manifest: dict[str, tuple[int, int, str]] = {}
        batch: list[tuple[Record, list[Permission]]] = []
        failed = 0
        unreadable: set[str] = set()
        changed = 0

        async def flush() -> None:
            nonlocal batch
            if batch:
                await self.data_entities_processor.on_new_records(batch)
                batch = []

        # Directories first, shallow to deep, so a parent exists before its children.
        # A directory counts only if a file survived; those are known after the loop,
        # so files are collected and written in a second pass.
        pending: list[tuple[scan.Entry, str]] = []
        left_out = 0
        for e in entries:
            why = self._left_out_by_path(e.rel)
            if why:
                # A file a path rule leaves out (a credential file, say) never gets a record, whatever its type, and is never read; a record it
                # had is retired below as gone.
                manifest[e.rel] = (e.mtime_ns, e.size, "")
                self._left_out(e.rel, why)
                left_out += 1
                continue
            old = prev.get(e.rel)
            # Unchanged: the same stamp and size, or (where the row's sha is known) the same sha; a known different sha is a change whatever the stamp says.
            forced = self._force_reindex(e.rel)  # a file the connector knows must be sent again whatever the stamp, the size or the sha say
            if old and not forced and ((e.sha and old[2] and old[2] == e.sha) or (old[0] == e.mtime_ns and old[1] == e.size and not (e.sha and old[2] and old[2] != e.sha))):
                manifest[e.rel] = old
                if e.rel in candidates and await self._reader_changed(e, old[2], kinds[external_id(e.rel)], manual_only):
                    pending.append((e, old[2]))
                continue
            try:
                sha, binary = await asyncio.to_thread(self._inspect, e)
            except (scan.PathRefused, OSError) as exc:
                failed += 1
                unreadable.add(e.rel)
                self._log_failure("local_folder.file_unreadable", exc, logging.WARNING, rel=e.rel)
                if not old and e.rel in decided_before:
                    manifest[e.rel] = UNDECIDED  # a row dropped to be decided again is not lost to a read that fails, and is read again next sync
                elif old:
                    manifest[e.rel] = old  # keep it; do not delete on a read error
                continue
            has_ext = "." in e.rel.rsplit("/", 1)[-1]
            name = e.rel.rsplit("/", 1)[-1]
            is_doc = has_ext and _mime(name, name.rsplit(".", 1)[-1].lower()) in DOCUMENT_MIMES
            if binary and not is_doc and not (has_ext and detect_language(e.rel)):
                manifest[e.rel] = (e.mtime_ns, e.size, "")  # known skip
                continue
            manifest[e.rel] = (e.mtime_ns, e.size, sha)
            if old and old[2] == sha and not forced:
                # Touched, content identical: filed again only when the registry gives it another reader now.
                if e.rel in candidates and await self._reader_changed(e, sha, kinds[external_id(e.rel)], manual_only):
                    pending.append((e, sha))
                continue
            pending.append((e, sha))

        live = {r for r, v in manifest.items() if v[2]}
        dirs = {d for r in live for d in _ancestors(r)}
        for d in sorted(dirs - prev_dirs, key=lambda x: x.count("/")):
            batch.append((self._folder_record(d), []))
            if len(batch) >= self.batch_size:
                await flush()
        await flush()
        for e, sha in self._in_index_order(pending):
            try:
                rec = await asyncio.to_thread(self._file_record, e, sha, manual_only)  # it may read the file (is it generated?): not on the shared loop
            except HeadUnreadable as exc:
                # Not decided, so not recorded as decided: the stored state stays as it was (a record it had is kept, a new file has none)
                # and the file is classified again at the next sync, whether or not it changed.
                failed += 1
                unreadable.add(e.rel)
                self._log_failure("local_folder.file_unclassified", exc, logging.WARNING, rel=e.rel)
                old = prev.get(e.rel)
                if not old and e.rel in decided_before:
                    manifest[e.rel] = old = UNDECIDED  # dropped to be decided again: kept, and read again next sync
                    live.discard(e.rel)
                elif old:
                    manifest[e.rel] = old
                    if not old[2]:
                        live.discard(e.rel)  # a left-out row: the file is not live, or the report of it is dropped while the head keeps failing
                else:
                    manifest.pop(e.rel, None)
                    live.discard(e.rel)
                continue
            if rec is None:
                manifest[e.rel] = (e.mtime_ns, e.size, "")
                live.discard(e.rel)
                continue
            batch.append((rec, []))
            changed += 1
            if len(batch) >= self.batch_size:
                await flush()
        await flush()

        # A path that changed between file and directory is live under its new kind: never delete it.
        gone = [r for r, v in prev.items() if v[2] and r not in live and r not in dirs]
        gone_dirs = prev_dirs - dirs - live
        undeleted = await self._delete([*gone, *sorted(gone_dirs, key=lambda x: -x.count("/"))])
        for r in undeleted:  # retry next run
            if r in prev:
                manifest[r] = prev[r]
        deleted_fail = len(undeleted)

        # Every run: records for paths the walk no longer sees (old root, an earlier instance, a lost delete).
        # Paths that failed to read this run are kept, so a transient error never deletes.
        held = unreadable | {a for u in unreadable for a in _ancestors(u)}
        keep = live | dirs | held | set(undeleted)
        unpruned = await self._prune_unseen(keep, stored)
        deleted_fail += len(unpruned)
        if stored is not None:
            kept = [stored[x] for x in {external_id(r) for r in held} if x in stored]
            if kept:
                self.data_entities_processor.note_kept_records(self.connector_id, kept)
        elif unreadable:
            self._sync_incomplete = True

        self.logger.info(
            "Folder sync of connector %s: %d walked, %d changed, %d removed, %d unreadable, %d delete failures, %d files left out by path rules",
            self.connector_id, len(entries), changed, len(gone) + len(gone_dirs) - deleted_fail, failed, deleted_fail, left_out,
        )
        # A path whose record could not be retired still has it: not reported as left out until the retry removes it.
        # Without the stored-record listing nothing was pruned and a gitignored file's old record cannot be ruled out,
        # so gitignored files wait for a sync that could list them.
        # A record kept on purpose (its file could not be read) is held too: its file is not reported left out while the record stays. Only a record
        # that is stored: a file ruled out earlier has none, and its report stays.
        kept_ids = {external_id(x) for x in held if stored is not None and external_id(x) in stored}
        still_held = {external_id(x) for x in (*undeleted, *unpruned)} | kept_ids
        reportable = gitignored if stored is not None else {}
        # Likewise a file left out by any rule: its old record cannot be ruled out without the stored listing. It is withheld unless the previous sync
        # already knew it as left out (a row with no hash that no earlier sync left unconfirmed), and reported by the first sync that can list.
        excluded_now = dict(getattr(self, "_excluded", {}))
        unlisted: dict[str, str] = {}
        if stored is None:
            unlisted = {
                r: why for r, why in excluded_now.items()
                if not (unconfirmed_known and r in prev and not prev[r][2] and r not in unconfirmed)
            }
            unlisted |= {r: why for r, why in unconfirmed.items() if r not in excluded_now}
        else:
            # A sync that could list reports what it has ruled out: the paths an earlier sync withheld, whose record is gone and whose row is
            # still a left-out row (an unchanged file is not decided again, so it is not in this sync's own list).
            for r, why in unconfirmed.items():
                if r not in excluded_now and r in manifest and not manifest[r][2] and external_id(r) not in still_held:
                    self._left_out(r, why)
            excluded_now = dict(getattr(self, "_excluded", {}))
        # What stays unconfirmed: in a sync that cannot list, what it withheld; in one that can, what it could not retire (its row is a left-out row
        # and the delete or the prune of its record failed).
        still_unconfirmed = ({**unlisted, **({} if unconfirmed_known else {UNKNOWN: ""})}) if stored is None else {
            r: excluded_now.get(r) or unconfirmed.get(r) or "left_out" for r, v in manifest.items() if not v[2] and external_id(r) in still_held
        }
        await self._sync_finished({r: manifest[r][1] for r in live if r in manifest},
                                  {r for r in (*manifest, *reportable) if external_id(r) not in still_held and r not in unlisted})
        await self.record_sync_point.update_sync_point(self._sync_key(), {
            # A JSON string: the Neo4j store refuses a list of lists as a property.
            "files": json.dumps([[r, *v] for r, v in manifest.items()]),
            "dirs": sorted(dirs | {d for d in prev_dirs if d in undeleted}),
            "root": self._root_identity(),
            "unconfirmed": json.dumps(still_unconfirmed, sort_keys=True),
            "last_sync_time": started,
        })

    def _root_identity(self) -> str:
        """What the sync point records as 'the tree these files belong to'; a different one resets the file list."""
        return str(self.root)

    def _may_index_code(self, entry: scan.Entry, name: str) -> tuple[bool, Any]:  # noqa: ANN401, RUF100
        """Whether a code file gets a record, and its role; a connector with more to go on than the path overrides it."""
        return should_index_code_file(entry.rel, name)

    def _left_out_by_path(self, rel: str) -> str | None:
        """Why the file at ``rel`` gets no record whatever it holds (it is not even read), or None; a connector with more rules overrides it."""
        return "sensitive" if is_sensitive_path(rel) else None

    def _left_out(self, rel: str, why: str) -> None:
        """A file the sync gives no record on purpose, and why; a connector that reports these overrides it."""

    def _in_index_order(self, pending: list[tuple[scan.Entry, str]]) -> list[tuple[scan.Entry, str]]:
        return pending

    async def _sync_finished(self, live: dict[str, int], walked: set[str] | None = None) -> None:
        """Called at the end of a sync with the size of every file that has a record, and every path the walk saw."""

    async def run_incremental_sync(self) -> None:
        await self.run_sync()

    async def _delete(self, ext_ids: list[str]) -> list[str]:
        """Retire records by external id; return the ids that failed."""
        if ext_ids:
            await self._before_delete()  # a sync that can no longer vouch for what it read deletes nothing
        failed = []
        for x in ext_ids:
            try:
                rec = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, external_id(x)
                )
                if rec is not None:
                    await self.data_entities_processor.on_record_deleted(record_id=rec.id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed.append(x)
                self._log_failure("local_folder.record_delete_failed", exc, logging.ERROR, rel=x)
        return failed

    def _assert_root_present(self) -> None:
        """A hook for a root that can go away while a sync reads it (the Local Repository's pinned generation): the walk reads a missing folder as an
        empty tree, and reconciliation would then retire every stored record. The Folder's own root is not checked, as before."""

    def _refile_candidates(self, prev: dict[str, tuple[int, int, str]], kinds: dict[str, tuple[str, str | None]]) -> set[str]:
        """Paths whose stored record is read differently from the one the name would get now (a type the indexer
        refused, or source filed as a plain file). Only these are looked at again when their bytes are unchanged."""
        out = set()
        for rel, row in prev.items():
            kept = kinds.get(external_id(rel))
            if kept is None or not row[2]:
                continue
            name = rel.rsplit("/", 1)[-1]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else None
            want = RecordType.CODE_FILE.value if detect_language(name) else RecordType.FILE.value
            if want == RecordType.CODE_FILE.value and kept[0] == RecordType.FILE.value and not config_for_extension(ext):
                try:
                    settled = not self._may_index_code(scan.Entry(rel, 0, 0), name)[0]
                except HeadUnreadable:
                    continue  # gone or unreadable now: a deletion is the walk's to find, an unreadable one is looked at again at the next sync
                if settled:
                    want = RecordType.FILE.value  # source with no grammar that the code rule leaves out: settled as a plain file
            new_mime = _mime(name, ext)
            if file_types.keeps_stored_mime(kept[1], new_mime, name) and kept[0] == want:
                continue  # a .log/.cfg stored as text/plain keeps being read as text
            if kept[0] != want or _reader(*kept, ext, name) != _reader(want, new_mime, ext, name):
                out.add(rel)
        return out

    async def _reader_changed(self, entry: scan.Entry, sha: str, kept: tuple[str, str | None], manual_only: bool) -> bool:  # noqa: FBT001
        """Whether the record this file gets now is read by another reader than the stored one."""
        try:
            rec = await asyncio.to_thread(self._file_record, entry, sha, manual_only)
        except HeadUnreadable:
            return True  # not decided: the file goes to the pending pass, which keeps its stored state and classifies it again at the next sync
        if rec is None:
            return False
        name = entry.rel.rsplit("/", 1)[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else None
        if rec.record_type.value == kept[0] and file_types.keeps_stored_mime(kept[1], rec.mime_type, name):
            return False
        return _reader(*kept, ext, name) != _reader(rec.record_type.value, rec.mime_type, ext, name)

    async def _stored_ids(self, kinds: dict[str, tuple[str, str | None]] | None = None) -> dict[str, str] | None:
        """The record id of every record the store holds for this connector by external id, or None if they cannot be listed.

        With *kinds*, also each record's (type, mime)."""
        ids: dict[str, str] = {}
        try:
            # No status filter: every record of the connector, trash included. A listing of all eight
            # statuses is the same set but not a sargable predicate.
            async for page in iter_record_pages(
                self.data_entities_processor.get_records_by_status, self.connector_id, None, page_size=PRUNE_PAGE, visibility=RecordVisibility.ALL,
            ):
                for r in page:
                    ids[r.external_record_id] = r.id
                    if kinds is not None:
                        kinds[r.external_record_id] = (getattr(r.record_type, "value", r.record_type), getattr(r, "mime_type", None))
            return ids
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log_failure("local_folder.records_not_listed", exc, logging.WARNING)  # the reconcile is skipped
            return None

    async def _prune_unseen(self, seen: set[str], stored: dict[str, str] | None) -> list[str]:
        """After a first full walk, retire records the walk did not see (an earlier instance left them)."""
        seen_ids = {external_id(s) for s in seen}
        return await self._delete([x for x in (stored or ()) if x not in seen_ids])

    # ---------------------------------------------------------- content
    async def _open_off_loop(self, rel: str) -> int:
        """``_open_for_reading`` in a worker thread. A request cancelled while the thread works still gets the descriptor it opens, and it is closed
        there: nothing is left to close it."""
        opening = spawn_in_request(asyncio.to_thread(self._open_for_reading, rel), name="local-folder-open")
        try:
            return await asyncio.shield(opening)
        except asyncio.CancelledError:
            def discard(done: asyncio.Future[int]) -> None:
                if done.cancelled() or done.exception() is not None:
                    return
                fd = done.result()
                getattr(self, "_opened", {}).pop(fd, None)
                with contextlib.suppress(OSError):
                    os.close(fd)

            opening.add_done_callback(discard)
            raise

    async def stream_record(
        self, record: Record, user_id: str | None = None, convertTo: str | None = None
    ) -> StreamingResponse:
        try:
            await self._load_config()
        except scan.PathRefused as exc:
            raise HTTPException(HttpStatusCode.NOT_FOUND.value, f"Folder is not available: {exc}") from exc
        rel = record.external_record_id or ""
        fd = None
        # The id is NFC; the disk name may be NFD (macOS-created files on Linux).
        for cand in (rel, unicodedata.normalize("NFD", rel)):
            try:
                fd = await self._open_off_loop(cand)  # it may read repository state: not on the shared loop
                break
            except scan.PathRefused as exc:
                last = exc
        if fd is None:
            raise HTTPException(HttpStatusCode.NOT_FOUND.value, f"File unavailable: {last}")
        name = rel.rsplit("/", 1)[-1]

        verifier, extra_headers = self._stream_info(fd)

        def read_next(f: Any) -> bytes:  # noqa: ANN401
            chunk = f.read(CHUNK)
            if chunk and verifier is not None:
                verifier.update(chunk)  # hashed in the reading thread, off the event loop
            return chunk

        async def body() -> AsyncGenerator[bytes, None]:
            with os.fdopen(fd, "rb") as f:
                chunk = await asyncio.to_thread(read_next, f)
                while chunk:
                    following = await asyncio.to_thread(read_next, f)
                    if verifier is not None and not following:
                        await asyncio.to_thread(verifier.finish)  # at the end of the file, before its last chunk goes out (off the loop: a mismatch hands the object to repair): a mismatch fails the read
                    yield chunk
                    chunk = following

        return StreamingResponse(
            body(), media_type=record.mime_type or "application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{name.encode("ascii", "replace").decode().replace(chr(34), "_")}"', **extra_headers},
        )

    # -------------------------------------------------------- lifecycle
    def handle_webhook_notification(self, notification: dict) -> None:
        raise NotImplementedError("Folder connector does not use webhooks")

    async def cleanup(self) -> None:
        self.root = None

    async def reindex_records(self, record_results: list[Record]) -> None:
        if record_results:
            await self.data_entities_processor.reindex_existing_records(record_results)

    @classmethod
    async def create_connector(
        cls, logger: Logger, data_store_provider: DataStoreProvider,
        config_service: ConfigurationService, connector_id: str, scope: str, created_by: str,
        data_entities_processor, **kwargs,  # noqa: ANN001, ANN003
    ) -> "FolderConnector":
        return cls(
            logger, data_entities_processor, data_store_provider, config_service,
            connector_id, scope, created_by,
        )

    async def get_filter_options(
        self, filter_key: str, page: int = 1, limit: int = 20,
        search: str | None = None, cursor: str | None = None,
    ) -> FilterOptionsResponse:
        raise NotImplementedError("Folder connector does not support dynamic filter options")
