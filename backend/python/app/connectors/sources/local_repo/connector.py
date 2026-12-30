"""Local Repository connector: a repository a client pushed to the server.

Everything is the Folder connector's (walk, .gitignore, manifest reconcile, deletes, records, content read-back) except where the
root comes from. A Folder root is a host path an administrator allowed; here the root is the server's own mirror of the pushed
files, derived from the org and user of the connector's owner and the repository key in its config (``store.tree_of``). The key
can only ever select one of the owner's own mirrors, and the whole root is one repository, so its code files are filed under
the repository group the code graph lists. As on GitHub and GitLab, files the root ``.gitattributes`` marks ``linguist-generated`` or
``linguist-vendored`` get no record, whatever their type.
"""
import asyncio  # noqa: I001
import hashlib
import os
import time
from pathlib import Path
from typing import Any

from app.config import file_types
from app.config.constants.arangodb import Connectors, MimeTypes, PermissionModel, ProgressStatus
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.connector_builder import (
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    CustomField,
    SyncStrategy,
)
from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_folder.connector import FolderConnector, HeadUnreadable, _cfg, _ext_allowed
from app.connectors.sources.local_repo import code_rule, snapshot_walk, store
from app.core.org_context import spawn_detached
from app.connectors.sources.local_repo.store import LOCAL_REPO_CONNECTOR_NAME, REPO_KEY
from app.models.entities import FileRecord
from app.utils.time_conversion import get_epoch_timestamp_in_ms

REPOSITORY_REMOVED = "nothing has been pushed to this repository, or it was removed"  # the one refusal for a repository that is not there, on every path



@(
    ConnectorBuilder(LOCAL_REPO_CONNECTOR_NAME)
    .as_code_repository()
    .in_group("Local Storage")
    .with_supported_auth_types("NONE")
    .with_description("A repository pushed from a developer's machine through the Local Repository API. Code is indexed with its language.")
    .with_info("Created when a repository is pushed. Only the person who pushed the repository can see it.")
    .with_categories(["Local", "Code"])
    .with_scopes([ConnectorScope.PERSONAL.value])
    .with_permission_model(PermissionModel.APP_LEVEL)
    .configure(
        lambda builder: builder.with_icon("/icons/connectors/folder.svg")
        .with_realtime_support(False)
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL], selected=SyncStrategy.SCHEDULED)
        .with_scheduled_config(True, 15)
        .with_sync_support(True)
        .with_agent_support(False)
        .with_hide_connector(True)  # not offered in the "add a connector" list: a push creates it
        .add_sync_custom_field(
            CustomField(name=REPO_KEY, display_name="Repository key", field_type="TEXT", required=False,
                        description="Set when the repository is pushed. Do not change.")
        )
        .add_sync_custom_field(CommonFields.batch_size_field())
        .add_filter_field(CommonFields.file_extension_filter(repository=True))
    )
    .build_decorator()
)
class LocalRepoConnector(FolderConnector):
    CONNECTOR = Connectors.LOCAL_REPO
    FILTER_KEY = "localrepository"
    DEFAULT_IGNORES = scan.PUSHED_REPO_IGNORES  # the client already applied .gitignore; see scan.PUSHED_REPO_IGNORES

    MAX_LINKS = store.MAX_FILE_LINKS  # one link per retained generation that shares the file, plus a staged object and one spare (all server-made)

    # What the store admits for the readers that take large text (csv, tsv, json, yaml) is a transport bound, not the Folder's 5 MB: the walk takes
    # what a push could store, so no file is reported stored and then left out. A smaller ``max_file_size_mb`` in the config still applies.
    DEFAULT_MAX_MB = (store.MAX_BODY_BYTES - store.ENVELOPE_BYTES) / (1024 * 1024)

    _linguist = code_rule.NO_RULES

    async def _load_config(self) -> None:
        await super()._load_config()
        # The pushed tree is what git lists, its .gitignore already applied by the client. Applying the mirror's own .gitignore again would prune a
        # tracked file that a pattern still matches (git keeps tracking it), a file the push accepted and counted.
        self.use_gitignore = False

    async def run_sync(self) -> None:
        """One generation is read for the whole sync: pinned (marked, so no commit removes it) when the sync first needs the root.

        With ``PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS`` set, the generation is read from the manifest instead of the tree: the sync holds a lease on it,
        renewed by a timer while it works, and checks the lease before it deletes anything."""
        self._pinned: tuple[Path, Any] | None = None
        self._linguist = code_rule.NO_RULES
        self._syncing = True
        self._lease = None
        began = time.monotonic()
        try:
            await super().run_sync()
            # In snapshot mode the files read are the lease's: a commit can land between the pin and the lease.
            empty = self._lease["g"] == 0 if self._lease is not None else (
                self._pinned is not None and self._pinned[0].name == store.EMPTY_GENERATION)
            if empty:
                self.last_sync_summary = {ConnectorStateKeys.NOTHING_SENT_YET: True}
            if self._reads_snapshots():
                await asyncio.to_thread(self._repo().note_sync_cost, time.monotonic() - began)
        finally:
            self._syncing = False
            pinned, self._pinned = self._pinned, None
            if pinned is not None:
                await asyncio.to_thread(pinned[1])  # removing the mark touches the disk
            await self._release_lease()

    # ---------------------------------------------------------- reading a snapshot of the manifest
    @staticmethod
    def _reads_snapshots() -> bool:
        return (os.environ.get("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS") or "").strip().lower() in ("1", "true", "yes")

    def _repo(self) -> store.Repo:
        return store.Repo(self.data_entities_processor.org_id, self.created_by, self._repo_key)

    async def _take_lease(self) -> None:
        """Read the current generation and take a lease on it in one transaction; a timer renews it while the sync reads."""
        repo = self._repo()
        try:
            seconds = await asyncio.to_thread(repo.lease_seconds)
            lease_id, g = await asyncio.to_thread(repo.pin_lease, seconds, f"sync:{self.connector_id}")
        except FileNotFoundError as exc:
            raise scan.PathRefused(REPOSITORY_REMOVED) from exc
        self._lease = {"id": lease_id, "g": g, "seconds": seconds, "lost": False, "ok_at": time.time()}
        # The rows are read at the leased generation, so its rules are too: a commit between the pin of the tree and the lease may have changed them.
        leased = repo.generations / f"g{g:06d}"
        if not leased.is_dir():
            raise scan.PathRefused("the generation this sync reads is not available")
        self._linguist = code_rule.read_linguist(leased)
        self._lease["task"] = spawn_detached(self._keep_lease(), name="local-repo-lease")

    async def _keep_lease(self) -> None:
        lease = self._lease
        while lease is not None and not lease["lost"]:
            await asyncio.sleep(max(lease["seconds"] / 3, 0.05))
            if await asyncio.to_thread(self._repo().renew_lease, lease["id"], lease["seconds"]):
                lease["ok_at"] = time.time()
            else:
                await self._lease_lost(lease)

    async def _lease_lost(self, lease: dict[str, Any]) -> None:
        """Expired before a renewal got through: what was read may have been collected. The gap is kept, so the next lease outlasts it."""
        lease["lost"] = True
        await asyncio.to_thread(self._repo().note_lease_gap, time.time() - lease["ok_at"])

    async def _release_lease(self) -> None:
        lease, self._lease = getattr(self, "_lease", None), None
        if lease is not None:
            lease["task"].cancel()
            await asyncio.to_thread(self._repo().release_lease, lease["id"])

    async def _before_delete(self) -> None:
        """No record is retired by a sync that lost its lease: the generation it read may have been collected, and an absent file would be taken for a removed one."""
        lease = getattr(self, "_lease", None)
        if lease is None:
            return
        if lease["lost"] or not await asyncio.to_thread(self._repo().renew_lease, lease["id"], lease["seconds"]):
            if not lease["lost"]:
                await self._lease_lost(lease)
            if not self._repo().exists():
                raise scan.WalkFailed(f"{REPOSITORY_REMOVED}; nothing was deleted")
            raise scan.WalkFailed("the sync's lease on its generation ran out; nothing was deleted, and the next sync reads the whole repository again")

    def _list_entries(self, sync_filters: Any, skipped: dict[str, str] | None = None) -> list[scan.Entry]:  # noqa: ANN401
        lease = getattr(self, "_lease", None)
        if lease is None:
            return super()._list_entries(sync_filters, skipped)
        repo, g = self._repo(), lease["g"]

        try:
            self._resend = {scan.safe_name(p): p for p in repo.resend_paths()}
            self._resend_done = set()  # the requests whose file was read and decided this run
            rows = repo.snapshot_entries(g)
            entries = [e for e in snapshot_walk.entries(rows, lambda folder: self._read_ignore_file(repo, g, folder), self.user_patterns, self.max_bytes, self.use_gitignore, self.DEFAULT_IGNORES)
                       if _ext_allowed(e.rel, sync_filters)]
        except FileNotFoundError as exc:  # removed while it was listed: the one refusal, not the store's path
            raise scan.WalkFailed(f"{REPOSITORY_REMOVED}; nothing was deleted") from exc
        self._resend_done |= set(self._resend) - {e.rel for e in entries}  # a request for a file that is no longer listed has nothing to be sent again: forgotten
        return entries

    @staticmethod
    def _read_ignore_file(repo: store.Repo, g: int, folder: str) -> str | None:
        """The ``.gitignore`` of ``folder`` as generation ``g`` has it, read from its object and checked against the row's sha-256 before it becomes
        ignore rules. Bytes that are not the row's are never applied: the object is taken away (the repair pass makes it again from the verified tree
        file) and the listing fails, so nothing is indexed or retired from a wrong view."""
        row = repo.snapshot_row(g, f"{folder}/.gitignore" if folder else ".gitignore")
        if row is None:
            return None
        fd = repo.open_object(row[0], row[1])
        with os.fdopen(fd, "rb") as f:
            data = f.read()
        if hashlib.sha256(data).hexdigest() != row[0]:
            repo.report_damaged_object(row[0])
            raise scan.WalkFailed("the stored bytes of a .gitignore are not what their row says; nothing was deleted, and the next sync reads the repository again")
        return data.decode("utf-8", "replace")

    def _force_reindex(self, rel: str) -> bool:
        return rel in getattr(self, "_resend", {})

    def _inspect(self, entry: scan.Entry) -> tuple[str, bool]:
        sha, binary = super()._inspect(entry)
        if self._reads_snapshots() and entry.sha and sha != entry.sha:
            # The object is not the bytes its row names: it is never indexed as them. The file is unreadable this run (its record, if it has one,
            # stays), and the object is taken away so the repair pass makes it again from the verified tree file or marks the row missing.
            self._repo().report_damaged_object(entry.sha)
            raise scan.PathRefused("the stored bytes are not what their row says")
        return sha, binary

    def _stream_info(self, fd: int) -> tuple[Any, dict[str, str]]:
        """In snapshot mode every content read, whatever its size, carries its length and the row's sha-256 in headers, so the receiver can refuse a short
        or wrong body whatever happens to the stream in between, and is hashed as it is served and checked at the end of the file, before the last chunk
        goes out. The sha and size are the ones captured when the object was opened (a commit that lands meanwhile changes neither). Nothing is buffered."""
        opened = self._opened.pop(fd, None) if hasattr(self, "_opened") else None
        if opened is None:
            return None, {}
        expected, size = opened
        repo = self._repo()

        class Check:
            def __init__(self) -> None:
                self.h = hashlib.sha256()

            def update(self, chunk: bytes) -> None:
                self.h.update(chunk)

            def finish(self) -> None:
                if self.h.hexdigest() != expected:
                    repo.report_damaged_object(expected)  # the object whose bytes were read, and no other
                    raise scan.PathRefused("the stored bytes are not what their row says")

        return Check(), {"Content-Length": str(size), "X-Content-SHA256": expected}

    def _open_for_reading(self, rel: str) -> int:
        """A content read: the descriptor, and (in snapshot mode) the sha and size of the row it was opened for, remembered for ``_stream_info``."""
        if not self._reads_snapshots():
            try:
                return super()._open_for_reading(rel)
            except scan.PathRefused as exc:
                if not self._repo().exists():
                    raise scan.PathRefused(REPOSITORY_REMOVED) from exc
                raise
        fd, row = self._open_row(rel)
        if not hasattr(self, "_opened"):
            self._opened: dict[int, tuple[str, int]] = {}
        self._opened[fd] = (row[0], row[1])
        return fd

    def _open_row(self, rel: str) -> tuple[int, tuple[str, int, int]]:
        """Open the object of the row at the sync's generation (outside a sync, at the current one): the descriptor and the row it was opened for."""
        lease = getattr(self, "_lease", None)
        repo = self._repo()
        try:
            g = lease["g"] if lease is not None else repo.generation()
            row = repo.snapshot_row(g, scan.normalize_rel(scan.decode_name(rel)))
            if row is None:
                raise scan.PathRefused(REPOSITORY_REMOVED if not repo.exists() else "no such file at this generation")
            return repo.open_object(row[0], row[1]), row
        except store.StoreError as exc:
            raise scan.PathRefused(f"cannot open: {exc.reason}") from exc
        except FileNotFoundError as exc:  # the repository was removed while the sync ran
            raise scan.PathRefused("cannot open: the repository is gone") from exc

    def _open_fd(self, rel: str) -> int:
        """In snapshot mode the file is the object of the row at the sync's generation (outside a sync, at the current one), checked against the row."""
        if not self._reads_snapshots():
            return super()._open_fd(rel)
        return self._open_row(rel)[0]

    async def _load_config(self) -> None:
        await super()._load_config()
        # The pushed tree is what git lists, its .gitignore already applied by the client. Applying the mirror's own .gitignore again would prune a
        # tracked file that a pattern still matches (git keeps tracking it), a file the push accepted and counted.
        self.use_gitignore = False
        if getattr(self, "_syncing", False) and self._reads_snapshots() and getattr(self, "_lease", None) is None:
            await self._take_lease()  # once per sync, after the repository's key is known and before anything is read

    def _resolve_root(self, sync_cfg: Any) -> Path:  # noqa: ANN401
        # The refusals of the syncs so far, by path. Not reset here: the indexer's content reads call this too, in the middle of a sync, and a reset
        # then forgot every file refused before it. A stale entry is harmless: _sync_finished drops paths that are gone or have a record.
        self.__dict__.setdefault("_excluded", {})
        key = self._repo_key = str(_cfg(sync_cfg, REPO_KEY, "")).strip()
        repo: store.Repo | None = None
        try:
            repo = store.Repo(self.data_entities_processor.org_id, self.created_by, key)
            if getattr(self, "_syncing", False):
                # Content reads during the sync come through here too: they get the generation the sync is reading, not a newer one.
                if getattr(self, "_pinned", None) is None:
                    self._pinned = repo.pin()
                    self._linguist = code_rule.read_linguist(self._pinned[0])  # the rules of the generation the sync reads
                root: Path | None = self._pinned[0]
            else:
                root = repo.current_tree()
        except store.StoreError as exc:
            if repo is not None and not repo.exists():
                raise scan.PathRefused(REPOSITORY_REMOVED) from exc
            if exc.reason == "not_pushed":
                raise scan.PathRefused("nothing has been pushed to this repository yet") from exc
            raise scan.PathRefused(f"repository is not available ({exc.reason})") from exc
        except FileNotFoundError as exc:  # the repository was removed while the sync ran
            raise scan.PathRefused("repository is not available (gone)") from exc
        if root is None:
            raise scan.PathRefused(REPOSITORY_REMOVED if not repo.exists() else "nothing has been pushed to this repository yet")
        self._repo_dir = str(repo.dir)
        try:
            self.repo_name = repo.meta().get("name")
        except FileNotFoundError as exc:
            raise scan.PathRefused("repository is not available (gone)") from exc
        self.web_base = f"local-repo://{self.connector_id}"  # not the repository key: the key is the client's handle and does not belong in a search result
        return root

    def _root_identity(self) -> str:
        # The repository, not the generation: every commit is a new generation, and a changed identity would re-read every file. Two things are
        # part of it because they change which unchanged files have records, which only a re-read finds: the selection version (a change to
        # what becomes a record, ``code_rule.SELECTION_VERSION``, resets the manifest once, so rows cached as "left out" or with the old mime are
        # decided again), and the linguist rules (another tree).
        digest = code_rule.rules_digest(self._linguist)
        base = f"{self._repo_dir}#selection{code_rule.SELECTION_VERSION}"
        return f"{base}#linguist={digest}" if digest else base

    # The walk names files in their stored form (``scan.safe_name``: a literal "%" is "%25"); the rules, like the commit, judge the real path.
    def _left_out_by_path(self, rel: str) -> str | None:
        return super()._left_out_by_path(rel) or ("gitattributes" if self._linguist.excludes(scan.decode_name(rel)) else None)

    def _may_index_code(self, entry: scan.Entry, name: str) -> tuple[bool, Any]:  # noqa: ANN401, RUF100
        """The shared rule (``code_rule.decide``) on the file as the sync reads it; a refusal is remembered with its reason."""
        unread: list[bool] = []

        def head() -> bytes | None:
            data = self._head(entry)
            if data is None:
                unread.append(True)
            return data

        ok, role, why = code_rule.decide(scan.decode_name(entry.rel), head, self._linguist)
        if unread and ok:
            # Kept only because the read failed (a look-alike name that cannot be read stays out): not a decision to record, so the sync keeps what it had.
            raise HeadUnreadable(f"{entry.rel}: its head could not be read")
        self._excluded.pop(entry.rel, None)
        if why:
            self._excluded[entry.rel] = why
        return ok, role

    def _assert_root_present(self) -> None:
        """The generation this sync pinned must still be there: a missing one is not an empty repository. Its records are kept and the sync fails, and
        the next one pins the current generation (the store keeps only the newest ones, and marks left by killed runs can crowd a live one out)."""
        if self.root is None or not self.root.is_dir():
            raise scan.PathRefused("the generation this sync was reading is gone; the next sync reads the current one")

    def _left_out(self, rel: str, why: str) -> None:
        self._excluded[rel] = why

    def _head(self, entry: scan.Entry) -> bytes | None:
        try:
            fd = self._open_fd(entry.rel)
        except (scan.PathRefused, OSError):
            return None
        try:
            return os.pread(fd, code_rule.HEAD_BYTES, 0)
        finally:
            os.close(fd)

    async def _sync_finished(self, live: dict[str, int], walked: set[str] | None = None) -> None:
        sent = getattr(self, "_resend", None)
        done = {rel for rel in (sent or {}) if rel in getattr(self, "_resend_done", set())}
        if done:  # sent again this run: forgotten. A request whose file could not be read or classified stays for the next sync.
            await asyncio.to_thread(self._repo().clear_resend, {sent[rel] for rel in done})
        self._resend = {rel: p for rel, p in (sent or {}).items() if rel not in done}
        # What `status` shows: the files left out altogether, by reason.
        repo = store.Repo(self.data_entities_processor.org_id, self.created_by, self._repo_key)
        try:
            stored = repo.meta()
        except FileNotFoundError:
            return  # removed during the sync: there is no status to keep
        excluded = {rel: why for rel, why in {**stored.get("excludedFiles", {}), **self._excluded}.items() if walked is None or rel in walked}
        # a file that has a record now is no longer excluded
        excluded = {rel: why for rel, why in excluded.items() if rel not in live}
        await asyncio.to_thread(repo.update_meta, excludedFiles=excluded)  # not save_meta: a repository removed during the sync stays removed

    def _find_repos(self, entries: list[scan.Entry]) -> tuple[str, ...]:
        return ("",)  # the mirror is one repository, with no .git of its own

    @staticmethod
    def _read_text_as_text(rec: FileRecord) -> None:
        """A text file whose name guesses a mime the indexer has no reader for (``.xml``, ``.patch``, ``.rst``, ``.grd``, ``.webmanifest``) is read as plain text.

        The pushed files are text (binaries are refused at the push), and the mime is only a guess from the name. Left alone, such a file
        ends "PipesHub can't read .xml files yet". What the indexer already reads by mime or extension keeps its mime."""
        mime = str(rec.mime_type or "").lower()
        if not mime or mime.startswith("image/"):
            return  # an image is described by a vision model, not read as text
        ext = rec.extension or None
        if not file_types.gate_decision(mime=mime, extension=ext, record_name=rec.record_name, is_code_file=False, code_file_extension=None).supported:
            rec.mime_type = MimeTypes.PLAIN_TEXT.value

    def _file_record(self, entry: scan.Entry, sha: str, manual_only: bool):  # noqa: ANN202, FBT001
        rec = super()._file_record(entry, sha, manual_only)
        if self._force_reindex(entry.rel):
            self._resend_done.add(entry.rel)  # read and decided (a file that could not be read or classified never gets here, and keeps its request)
        if rec is not None and self._force_reindex(entry.rel):
            # The record's revision is the file's sha, and a record whose revision did not change keeps its indexing status, so a record that is sent
            # again because its stored bytes were made again carries a revision that differs, and is queued for indexing like any changed file.
            rec.external_revision_id = f"{sha}+{get_epoch_timestamp_in_ms()}"
        if isinstance(rec, FileRecord):
            self._read_text_as_text(rec)
        # An image (SVG included) is described by a vision model; with none set up (a fresh standalone) its record would fail and with it the
        # repository. It is left unindexed (not published to the indexer) rather than failed.
        tabular = str(getattr(rec, "extension", "") or "").lower() in ("csv", "tsv")  # read through a model, like an image
        if rec is not None and (str(getattr(rec, "mime_type", "")).startswith("image/") or tabular) and not manual_only:
            rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        return rec
