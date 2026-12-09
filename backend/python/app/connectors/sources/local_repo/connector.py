"""Local Repository connector: a repository a client pushed to the server.

Everything is the Folder connector's (walk, .gitignore, manifest reconcile, deletes, records, content read-back) except where the
root comes from. A Folder root is a host path an administrator allowed; here the root is the server's own mirror of the pushed
files, derived from the org and user of the connector's owner and the repository key in its config (``store.tree_of``). The key
can only ever select one of the owner's own mirrors, and the whole root is one repository, so its code files are filed under
the repository group the code graph lists. As on GitHub and GitLab, files the root ``.gitattributes`` marks ``linguist-generated`` or
``linguist-vendored`` get no record, whatever their type.
"""
import asyncio  # noqa: I001
import os
from pathlib import Path
from typing import Any

from app.config import file_types
from app.config.constants.arangodb import Connectors, MimeTypes, PermissionModel, ProgressStatus
from app.connectors.core.registry.connector_builder import (
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    CustomField,
    SyncStrategy,
)
from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_folder.connector import FolderConnector, HeadUnreadable, _cfg
from app.connectors.sources.local_repo import code_rule, store
from app.connectors.sources.local_repo.store import LOCAL_REPO_CONNECTOR_NAME, REPO_KEY
from app.models.entities import FileRecord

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
        """One generation is read for the whole sync: pinned (marked, so no commit removes it) when the sync first needs the root."""
        self._pinned: tuple[Path, Any] | None = None
        self._linguist = code_rule.NO_RULES
        self._syncing = True
        try:
            await super().run_sync()
        finally:
            self._syncing = False
            pinned, self._pinned = self._pinned, None
            if pinned is not None:
                await asyncio.to_thread(pinned[1])  # removing the mark touches the disk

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
        if root is None:
            raise scan.PathRefused(REPOSITORY_REMOVED if not repo.exists() else "nothing has been pushed to this repository yet")
        self._repo_dir = str(repo.dir)
        self.repo_name = repo.meta().get("name")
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
            fd = scan.safe_open(self.root, entry.rel, self.MAX_LINKS)
        except (scan.PathRefused, OSError):
            return None
        try:
            return os.pread(fd, code_rule.HEAD_BYTES, 0)
        finally:
            os.close(fd)

    async def _sync_finished(self, live: dict[str, int], walked: set[str] | None = None) -> None:
        # What `status` shows: the files left out altogether, by reason.
        repo = store.Repo(self.data_entities_processor.org_id, self.created_by, self._repo_key)
        excluded = {rel: why for rel, why in {**repo.meta().get("excludedFiles", {}), **self._excluded}.items() if walked is None or rel in walked}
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
        if isinstance(rec, FileRecord):
            self._read_text_as_text(rec)
        # An image (SVG included) is described by a vision model; with none set up (a fresh standalone) its record would fail and with it the
        # repository. It is left unindexed (not published to the indexer) rather than failed.
        tabular = str(getattr(rec, "extension", "") or "").lower() in ("csv", "tsv")  # read through a model, like an image
        if rec is not None and (str(getattr(rec, "mime_type", "")).startswith("image/") or tabular) and not manual_only:
            rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        return rec
