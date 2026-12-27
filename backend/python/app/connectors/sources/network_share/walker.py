"""Recursive share walk. Depends on INetworkShareDataSource, never on smbclient/pysmb."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.connectors.core.registry.filters import FilterCollection, IndexingFilterKey
from app.connectors.core.registry.folder_scope import FolderRole
from app.connectors.core.sync.sync_progress import report_filtered
from app.connectors.sources.network_share.entry import DirectoryEntry
from app.connectors.sources.network_share.errors import (
    AccessDeniedError,
    DirectoryListingError,
    NetworkShareAuthError,
)
from app.connectors.sources.network_share.filters import (
    date_bounds,
    passes_date_filters,
    passes_extension_filter,
    share_folder_scope,
)
from app.connectors.sources.network_share.pathing import (
    identity_rel_path,
    join_rel_path,
)
from app.connectors.sources.network_share.record_mapper import (
    MoveDecision,
    RecordMapper,
    SkipDecision,
    UpsertDecision,
    revision_id,
    usable_file_id,
)
from app.models.entities import FileRecord, Record
from app.models.permission import Permission
from app.utils.error_class import log_skipped_part

if TYPE_CHECKING:
    from datetime import datetime
    from logging import Logger

    from app.config.constants.arangodb import Connectors
    from app.connectors.sources.network_share.protocol import INetworkShareDataSource

ExistingLookup = Callable[[str], Awaitable[Record | None]]
FlushUpserts = Callable[[list[tuple[FileRecord, list[Permission]]]], Awaitable[None]]
FlushMoves = Callable[[list[tuple[str, FileRecord, list[Permission]]]], Awaitable[None]]
PermissionsFor = Callable[[FileRecord], list[Permission]]


@dataclass
class WalkResult:
    seen: set[str]
    complete: bool
    max_timestamp_ms: int = 0
    # External ids of the folders and files that failed to be read. What was
    # stored under them is still on the share as far as this walk knows.
    unread: set[str] = field(default_factory=set)
    # The folder patterns of the filter that matched a folder in this share.
    matched: frozenset[str] = frozenset()


@dataclass
class _HeldFolder:
    """A folder the walk passes through towards a possible match. Its record is
    written only once something under it is kept, so a pattern such as
    ``**/quotes`` does not write a record for every folder it looks in."""

    entry: DirectoryEntry
    parent_dir: str
    server_path: str
    nfc_path: str
    written: bool = False


@dataclass
class ShareWalker:
    data_source: INetworkShareDataSource
    mapper: RecordMapper
    logger: Logger
    connector_name: Connectors
    connector_id: str
    batch_size: int
    get_by_external_id: ExistingLookup
    get_by_revision: ExistingLookup
    flush_upserts: FlushUpserts
    flush_moves: FlushMoves
    permissions_for: PermissionsFor

    async def walk_share(
        self,
        share: str,
        sync_filters: FilterCollection,
        indexing_filters: FilterCollection,
    ) -> WalkResult:
        scope = share_folder_scope(sync_filters)
        tracker = scope.tracker()
        modified_after, modified_before, created_after, created_before = date_bounds(
            sync_filters
        )
        indexing_manual = not indexing_filters.is_enabled(
            IndexingFilterKey.FILES, default=True
        )
        seen: set[str] = {share}
        unread: set[str] = set()
        complete = True
        max_ts = 0
        upserts: list[tuple[FileRecord, list[Permission]]] = []
        moves: list[tuple[str, FileRecord, list[Permission]]] = []
        pending_moves: list[tuple[MoveDecision, DirectoryEntry, str, list[Permission]]] = []
        seen_file_ids: set[int] = set()
        # The folders the walk is inside right now, outermost first.
        open_dirs: list[tuple[int, datetime | None, datetime | None, str]] = []
        # The held folders above the one being walked, outermost first.
        held: list[_HeldFolder] = []
        # Where each walk starts, spelled as the saved values spell it, and for a
        # start that is only the fixed start of a pattern, that pattern.
        roots: list[tuple[str, str | None]] = []
        literal_starts = {scope.rules.normalise(form) for form in scope.spellings}
        # The folders named under Include (one inside another is walked as part of
        # that one), and the folders above them. A walk from a pattern's start reaches
        # them as entries, and must get to them as a walk starting there would.
        outer_literals = set() if scope.exclude else {
            form for form in literal_starts
            if form and not any(o != form and form.startswith(f"{o}/") for o in literal_starts)
        }
        toward_literals = {
            "/".join(parts[:i])
            for parts in (form.split("/") for form in outer_literals)
            for i in range(1, len(parts) + 1)
        }
        for prefix in scope.list_prefixes:
            directory = scope.spelled_root(prefix).rstrip("/")
            pattern = None
            if directory and scope.rules.normalise(directory) not in literal_starts:
                fixed = scope.rules.normalise(prefix)
                pattern = next(
                    (p.raw for p in scope.patterns if scope.rules.normalise(p.listing_prefix) == fixed),
                    None,
                )
            roots.append((directory, pattern))
        chosen_folders = {directory for directory, pattern in roots if directory and pattern is None}
        pattern_starts = {directory: pattern for directory, pattern in roots if pattern is not None}

        def keep_saved_under(server_path: str) -> None:
            """Keep what is stored under each saved folder at or below a folder that could
            not be read, as a walk starting at that saved folder would on its own failure.

            Both spellings are kept: the saved value's own, which a walk starting there
            writes, and the one this walk gives it when a pattern's walk starts above it.
            """
            failed = scope.rules.normalise(identity_rel_path(server_path))
            for form in scope.spellings:
                normal = scope.rules.normalise(form)
                if normal not in outer_literals or not (
                    not failed or normal == failed or normal.startswith(f"{failed}/")
                ):
                    continue
                mark_unread(form)
                spelled = ""
                for part in form.split("/"):
                    spelled = scope.spelled_child(spelled, part)
                mark_unread(spelled)

        def mark_failed(server_path: str) -> None:
            mark_unread(server_path)
            keep_saved_under(server_path)
        # Set when the store saved nothing of a batch; the walk then fails at its end.
        store_failure: Exception | None = None
        saved_any = False

        def mark_unread(server_path: str) -> None:
            nonlocal complete
            complete = False
            unread.add(f"{share}/{identity_rel_path(server_path)}" if server_path else share)
            # The folders above it are kept, not written: what is stored under the
            # unread folder still hangs from them.
            for folder in held:
                if not folder.written:
                    seen.add(f"{share}/{folder.nfc_path}")

        async def save(
            store: Callable[[list[Any]], Awaitable[None]],
            batch: list[Any],
            ids_of: Callable[[Any], list[str]],
        ) -> None:
            # A record the store always rejects failed its whole batch, which was
            # then kept and sent again with every later file. Each record is
            # retried alone, and only the ones that still fail are left unread.
            nonlocal complete, store_failure, saved_any
            try:
                await store(batch)
                saved_any = True
                return
            except NetworkShareAuthError:
                raise
            except Exception:
                self.logger.warning(
                    "Saving %d records failed; saving them one at a time", len(batch), exc_info=True
                )
            failure: Exception | None = None
            saved = False
            for item in batch:
                try:
                    await store([item])
                    saved = saved_any = True
                except NetworkShareAuthError:
                    raise
                except Exception as exc:
                    failure = exc
                    complete = False
                    ids = ids_of(item)
                    unread.update(ids)
                    log_skipped_part(self.logger, exc, "Failed to save %s", ids[0])
            # Nothing of the batch saved: the store is failing, unless it was one
            # record and the store has saved others, which makes it that record.
            # The walk goes on, so a store that recovers saves the rest.
            if failure is not None and not saved and (len(batch) > 1 or not saved_any):
                store_failure = failure

        async def flush() -> None:
            nonlocal upserts, moves
            if upserts:
                batch, upserts = upserts, []
                await save(self.flush_upserts, batch, lambda item: [item[0].external_record_id])
            if moves:
                batch_moves, moves = moves, []
                # A move that failed leaves the record at its old path, which the walk did not see.
                await save(
                    self.flush_moves,
                    batch_moves,
                    lambda item: [item[1].external_record_id, item[0]],
                )

        def enclosing_folder(entry: DirectoryEntry) -> str | None:
            # Samba follows a directory symlink on the server and lists it as a
            # plain folder with the target's file id. A link back up the tree
            # would be walked until the server gives up. Only a folder the walk
            # is inside counts: a second path elsewhere with the same id can be
            # a snapshot or a cloned volume, and skipping it drops its records.
            # The timestamps tell a nested mount that reuses an inode number apart.
            if entry.created_time is None and entry.last_write_time is None:
                return None
            for file_id, created, written, path in open_dirs:
                if file_id == entry.file_id and (created, written) == (
                    entry.created_time,
                    entry.last_write_time,
                ):
                    return path
            return None

        def leads_to_literal(nfc_path: str) -> bool:
            return scope.rules.normalise(nfc_path) in toward_literals

        def admit(
            entry: DirectoryEntry, parent_dir: str
        ) -> tuple[str, str, FolderRole] | None:
            """The entry's path, identity and role, or None when the filters leave it out."""
            if self.mapper.skip_reason(entry):
                return None
            server_path = join_rel_path(parent_dir, entry.name)
            if server_path is None or not server_path:
                return None
            nfc_path = identity_rel_path(server_path)
            if entry.is_directory:
                role = scope.folder_role(nfc_path)
                tracker.note_folder(nfc_path, role)
                if role is FolderRole.SKIP:
                    return None
            elif scope.includes_file(nfc_path):
                role = FolderRole.KEEP
            else:
                report_filtered("folder")
                return None
            if not passes_extension_filter(
                nfc_path, is_directory=entry.is_directory, sync_filters=sync_filters
            ):
                report_filtered("extension")
                return None
            if not passes_date_filters(
                entry,
                modified_after,
                modified_before,
                created_after,
                created_before,
            ):
                report_filtered("date")
                return None
            return server_path, nfc_path, role

        async def write_held() -> None:
            """Write the records of the held folders above a kept entry, outermost first."""
            for folder in held:
                if folder.written:
                    continue
                folder.written = True
                try:
                    await record(
                        folder.entry,
                        folder.parent_dir,
                        folder.server_path,
                        folder.nfc_path,
                        held_folder=True,
                    )
                except NetworkShareAuthError:
                    raise
                except Exception as e:
                    mark_failed(folder.server_path)
                    log_skipped_part(self.logger, e,
                        "Error writing the folder %s/%s", share, folder.server_path
                    )

        async def record(
            entry: DirectoryEntry,
            parent_dir: str,
            server_path: str,
            nfc_path: str,
            *,
            held_folder: bool = False,
        ) -> str | None:
            nonlocal max_ts
            ext_id = f"{share}/{nfc_path}"
            existing_by_id = await self.get_by_external_id(ext_id)
            existing_by_revision = None
            skip_revision_lookup = (
                existing_by_id is not None
                or not usable_file_id(entry.file_id)
                or entry.file_id in seen_file_ids
            )
            if not skip_revision_lookup:
                existing_by_revision = await self.get_by_revision(
                    revision_id(share, entry, nfc_path)
                )

            # A held folder was checked when the walk entered it, and is now one of
            # the folders the walk is inside.
            if not held_folder:
                if entry.is_directory and usable_file_id(entry.file_id):
                    inside = enclosing_folder(entry)
                    if inside is not None:
                        warn_link_loop(ext_id, inside)
                        return None
                await write_held()

            seen.add(ext_id)
            if entry.last_write_time is not None:
                ts = int(entry.last_write_time.timestamp() * 1000)
                max_ts = max(max_ts, ts)

            decision = self.mapper.classify(
                entry=entry,
                share=share,
                parent_dir=parent_dir,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                existing_by_id=existing_by_id,
                existing_by_revision=existing_by_revision,
                seen_file_ids=seen_file_ids,
                indexing_manual=indexing_manual,
            )
            if usable_file_id(entry.file_id) and entry.file_id is not None:
                seen_file_ids.add(entry.file_id)

            if isinstance(decision, SkipDecision):
                return None
            perms = self.permissions_for(decision.record)
            if isinstance(decision, MoveDecision):
                pending_moves.append((decision, entry, parent_dir, perms))
            elif isinstance(decision, UpsertDecision):
                upserts.append((decision.record, perms))
                if len(upserts) >= self.batch_size:
                    await flush()
            return server_path if entry.is_directory else None

        def warn_link_loop(ext_id: str, inside: str) -> None:
            self.logger.warning(
                "Not walking %s: it is %s, the folder that contains it (a link loop on the server)",
                ext_id,
                inside,
            )

        def respelled(entry: DirectoryEntry, parent_dir: str) -> DirectoryEntry:
            # Above a saved folder its record ids follow the saved spelling, as when
            # that folder is where the walk starts. Only the name changes: the file
            # id and times still tell a link loop and a rename.
            name = scope.spelled_child(parent_dir, entry.name).rsplit("/", 1)[-1]
            return entry if name == entry.name else dataclasses.replace(entry, name=name)

        async def pass_through(
            entry: DirectoryEntry,
            parent_dir: str,
            server_path: str,
            nfc_path: str,
            *,
            folder: _HeldFolder | None = None,
        ) -> None:
            if entry.is_reparse:
                return
            tracked = usable_file_id(entry.file_id)
            if tracked:
                inside = enclosing_folder(entry)
                if inside is not None:
                    warn_link_loop(f"{share}/{nfc_path}", inside)
                    return
                open_dirs.append(
                    (entry.file_id, entry.created_time, entry.last_write_time, f"{share}/{nfc_path}")
                )
            held.append(folder or _HeldFolder(entry, parent_dir, server_path, nfc_path))
            try:
                await traverse(server_path)
            finally:
                held.pop()
                if tracked:
                    open_dirs.pop()

        async def toward_skipped_literal(entry: DirectoryEntry, parent_dir: str) -> None:
            """Walk on through a folder whose name is never synced (``node_modules``, say)
            when a saved folder lies at or under it. Its record is not written, as when
            the walk starts at the saved folder, and what was stored for it stays."""
            if not entry.is_directory or entry.is_symlink or entry.is_reparse:
                return
            server_path = join_rel_path(parent_dir, entry.name)
            if not server_path:
                return
            nfc_path = identity_rel_path(server_path)
            if not leads_to_literal(nfc_path) or scope.folder_role(nfc_path) is FolderRole.SKIP:
                return
            seen.add(f"{share}/{nfc_path}")
            folder = _HeldFolder(entry, parent_dir, server_path, nfc_path, written=True)
            await pass_through(entry, parent_dir, server_path, nfc_path, folder=folder)

        async def materialize(entry: DirectoryEntry, parent_dir: str) -> None:
            """A folder above or at a chosen start, which its listing never shows."""
            admitted = admit(entry, parent_dir)
            if admitted is None:
                path = join_rel_path(parent_dir, entry.name)
                if path:
                    seen.add(f"{share}/{identity_rel_path(path)}")
                return
            server_path, nfc_path, role = admitted
            if role is FolderRole.PASS_THROUGH:
                held.append(_HeldFolder(entry, parent_dir, server_path, nfc_path))
            else:
                await record(entry, parent_dir, server_path, nfc_path)

        async def traverse(
            directory_path: str, *, prefix: bool = False, start: bool = False
        ) -> None:
            try:
                entries = await self.data_source.list_directory(share, directory_path)
            except FileNotFoundError:
                if directory_path in chosen_folders:
                    self.logger.warning(
                        "Folder %s/%s named in the folder filter does not exist",
                        share,
                        directory_path,
                    )
                    return
                if directory_path in pattern_starts:
                    self.logger.warning(
                        'Folder %s/%s, the fixed start of folder pattern "%s", does not exist',
                        share,
                        directory_path,
                        pattern_starts[directory_path],
                    )
                    return
                mark_failed(directory_path)
                self.logger.warning(
                    "Failed to list %s/%s: not found", share, directory_path
                )
                return
            except AccessDeniedError as exc:
                # Where the walk starts, or at or above a folder named in the filter, a
                # denial is more likely the account's session or the connector's settings
                # than a folder it lost.
                if start or leads_to_literal(identity_rel_path(directory_path)):
                    mark_failed(directory_path)
                    log_skipped_part(
                        self.logger, exc, "Failed to list %s/%s: %s", share, directory_path, exc
                    )
                    return
                # Below that it is the folder's own permissions: what the account
                # cannot list is not synced, and what was synced from it goes.
                self.logger.info(
                    "Not syncing %s/%s: the account may not list it", share, directory_path
                )
                return
            except (DirectoryListingError, OSError, ConnectionError) as exc:
                mark_failed(directory_path)
                log_skipped_part(
                    self.logger, exc, "Failed to list %s/%s: %s", share, directory_path, exc
                )
                return

            if prefix and directory_path:
                await self._materialize_ancestors(directory_path, materialize)

            for listed in entries:
                entry = respelled(listed, directory_path) if listed.is_directory else listed
                try:
                    admitted = admit(entry, directory_path)
                    if admitted is None:
                        await toward_skipped_literal(entry, directory_path)
                        continue
                    server_path, nfc_path, role = admitted
                    if role is FolderRole.PASS_THROUGH:
                        await pass_through(entry, directory_path, server_path, nfc_path)
                        continue
                    child_dir = await record(entry, directory_path, server_path, nfc_path)
                    if (
                        child_dir is not None
                        and entry.is_directory
                        and not entry.is_symlink
                        and not entry.is_reparse
                    ):
                        tracked = usable_file_id(entry.file_id)
                        if tracked:
                            open_dirs.append(
                                (
                                    entry.file_id,
                                    entry.created_time,
                                    entry.last_write_time,
                                    f"{share}/{identity_rel_path(child_dir)}",
                                )
                            )
                        try:
                            await traverse(child_dir)
                        finally:
                            if tracked:
                                open_dirs.pop()
                except NetworkShareAuthError:
                    # The server refused the account: every folder after this one fails the
                    # same way, and none of them is a folder that went away.
                    raise
                except Exception as e:
                    mark_failed(join_rel_path(directory_path, entry.name) or directory_path)
                    log_skipped_part(self.logger, e,
                        "Error processing %s in %s/%s",
                        entry.name,
                        share,
                        directory_path,
                    )

        async def selected_prefix_dirs(
            directory_path: str,
        ) -> list[tuple[int, datetime | None, datetime | None, str]] | None:
            """The folders along a selected path, or None when it must not be walked.

            Listing starts at the chosen path, so a reparse prefix is invisible to
            the child check, and neither the chosen folder nor the folders above it
            are ever listed as entries. A failed stat must not prune.
            """
            along: list[tuple[int, datetime | None, datetime | None, str]] = []
            parts = [part for part in directory_path.split("/") if part]
            for index in range(len(parts)):
                path = "/".join(parts[: index + 1])
                try:
                    info = await self.data_source.stat(share, path, follow=False)
                except NetworkShareAuthError:
                    raise
                except Exception as exc:
                    mark_failed(directory_path)
                    log_skipped_part(
                        self.logger, exc, "Failed to stat %s/%s before walking a selected folder: %s",
                        share,
                        path,
                        exc,
                    )
                    return None
                if info is None:
                    return along
                if info.is_symlink or info.is_reparse:
                    self.logger.warning(
                        "Not walking %s/%s: the path is a reparse point",
                        share,
                        path,
                    )
                    return None
                if usable_file_id(info.file_id):
                    along.append(
                        (
                            info.file_id,
                            info.created_time,
                            info.last_write_time,
                            f"{share}/{identity_rel_path(path)}",
                        )
                    )
            return along

        try:
            root = await self.data_source.stat(share, "")
        except Exception:  # only loses detection of a link to the share root
            root = None
        if root is not None and usable_file_id(root.file_id):
            open_dirs.append((root.file_id, root.created_time, root.last_write_time, share))

        for directory, _pattern in roots:
            # Each start writes the folders above it on its own, as it always did.
            held.clear()
            along = await selected_prefix_dirs(directory) if directory else []
            if along is None:
                continue
            open_dirs.extend(along)
            try:
                await traverse(directory, prefix=bool(directory), start=True)
            finally:
                del open_dirs[len(open_dirs) - len(along) :]
        held.clear()

        # Settled only after the whole walk: the revision lookup returns one record
        # per file id, so for a hard link walked before its other path it hands
        # back the record of a link that is still on the share.
        for decision, entry, parent_dir, perms in pending_moves:
            if decision.old_external_id in seen:
                fallback = self.mapper.classify(
                    entry=entry,
                    share=share,
                    parent_dir=parent_dir,
                    connector_name=self.connector_name,
                    connector_id=self.connector_id,
                    existing_by_id=None,
                    existing_by_revision=None,
                    seen_file_ids=(),
                    indexing_manual=indexing_manual,
                )
                if isinstance(fallback, UpsertDecision):
                    upserts.append((fallback.record, perms))
            else:
                moves.append((decision.old_external_id, decision.record, perms))
            if len(upserts) >= self.batch_size or len(moves) >= self.batch_size:
                await flush()

        await flush()
        if store_failure is not None:
            raise store_failure
        return WalkResult(
            seen=seen,
            complete=complete,
            max_timestamp_ms=max_ts,
            unread=unread,
            matched=tracker.matched(),
        )

    async def _materialize_ancestors(
        self,
        directory_path: str,
        materialize: Callable[[DirectoryEntry, str], Awaitable[None]],
    ) -> None:
        parts = [p for p in directory_path.split("/") if p]
        for i, name in enumerate(parts):
            parent = "/".join(parts[:i])
            synthetic = DirectoryEntry(
                name=name,
                is_directory=True,
                is_symlink=False,
                size=0,
                created_time=None,
                last_write_time=None,
                file_id=None,
            )
            await materialize(synthetic, parent)
