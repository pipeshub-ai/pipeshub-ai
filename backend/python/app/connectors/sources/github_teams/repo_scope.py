"""
Removing repositories that have left the sync's scope.

A repository leaves the scope when the admin selects another one, when it is deleted
on GitHub, or when the token can no longer read it. Its records, record groups and
checkpoints must go with it: left behind, they keep the permissions of the last sync
for good (or, after a full sync, sit unreachable in the index).

Only a complete scope resolution may remove anything. The caller passes the repository
ids it resolved and says whether the resolution was complete: every filter entry
answered 200 or a definite 404, and every org listing succeeded.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.connector.failure_notices import MAX_LISTED, listed
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.sync_point.sync_point import SyncPoint

    from .record_removal import RecordRemover

REPO_CHILD_GROUP_SUFFIXES = ("-work-items", "-pull-requests", "-code-repository")

# What ``still_in_scope`` answers when GitHub says 404 for a repository the filters still select: deleted,
# or no longer readable by the token (a removed token owner, a lapsed SSO session, an app restriction).
REPO_MISSING = "missing"
# A missing repository is hidden at once and deleted only after this long, so a lapse that is fixed within
# a week costs nothing. Days rather than runs: how many runs fit in a day is up to the admin's schedule.
MISSING_REPO_GRACE_MS = 7 * 24 * 3600 * 1000
# One sync point for all of them ({repo id: when it went missing}); ``keepOnFullSync`` carries it across
# the full sync that a filter change or a restart triggers.
_MISSING_KEY = generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, "missing-repos", "")
_KEEP_PAGE = 1000
# What ``_hide_or_remove`` answers for a hidden repository whose deletion date is unknown (the marker could not be read).
_DEADLINE_UNKNOWN = 0


def org_group_id(org_numeric_id: int) -> str:
    return f"org-{org_numeric_id}"


class RepoScopeReconciler:
    """Removes stored repositories and org groups the current scope no longer holds."""

    def __init__(
        self,
        processor: DataSourceEntitiesProcessor,
        remover: RecordRemover,
        sync_point: SyncPoint,
        connector_id: str,
        logger: Logger,
    ) -> None:
        self._processor = processor
        self._remover = remover
        self._sync_point = sync_point
        self._connector_id = connector_id
        self._logger = logger
        self.hidden_names: set[str] = set()  # lower-case names hidden by the last pass
        # False where every record of the connector is readable regardless of grants (an app-level
        # connector): withdrawing grants hides nothing there, so a missing repository is removed at once.
        self.hides_by_grants = True
        # Called with a removed repository's id, to drop its local git copy (set by the connector).
        self.on_repo_removed: Callable[[str], Awaitable[None]] | None = None

    async def remove_out_of_scope(
        self,
        repo_ids: set[int],
        still_in_scope: Callable[..., Awaitable[bool | str | None]] | None = None,
        notify: Callable[[str], None] | None = None,
    ) -> bool:
        """Remove the repositories the scope no longer holds; return False when one was
        kept (on doubt, or hidden for the grace period).

        ``still_in_scope(repo_id, stored_name)`` re-asks GitHub about each repository about to
        be removed: a listing paged by offset can drop a live repository when another one is
        deleted while it is read. False removes it (the filters no longer select it);
        ``REPO_MISSING`` (404 on a repository the filters still select) hides it for
        ``MISSING_REPO_GRACE_MS`` and removes it after that; True or None keeps it.
        A repository that is back in ``repo_ids`` is synced as usual, which restores its access.

        When the marker of missing repositories cannot be read, a missing repository still loses
        its grants but nothing of it is deleted and the marker is not written; its grace period
        starts at the first pass that reads the marker.
        """
        stored = await self._stored_groups()
        try:
            missing: dict[str, int] | None = await self._read_missing()
        except Exception as e:
            error_class.log_skipped_failure(
                self._logger, "github_teams.repo_scope.missing_read_failed", e, include_error_text=False,
            )
            missing = None
        before = dict(missing or {})
        hidden: list[tuple[str, int]] = []  # (name, delete_at)
        self.hidden_names = set()
        for external_id in [m for m in missing or {} if m not in stored or int(m) in repo_ids]:
            del missing[external_id]  # back, or gone for good by other means
        kept = False
        try:
            for external_id, name in sorted(stored.items()):
                if not external_id.isdigit() or int(external_id) in repo_ids:
                    continue
                answer = await still_in_scope(int(external_id), name) if still_in_scope is not None else False
                if answer == REPO_MISSING:
                    delete_at = await self._hide_or_remove(external_id, missing)
                    if delete_at is not None:
                        kept = True
                        hidden.append((name or external_id, delete_at))
                elif answer is not False:
                    if answer is True and missing is not None:
                        missing.pop(external_id, None)  # it answered: a later 404 starts a new grace period
                    self._logger.warning(
                        "GitHub repository id=%s is missing from the scope listing but GitHub "
                        "still answers for it; keeping it this sync.", external_id,
                    )
                    await self._keep_through_full_sync(external_id)
                    kept = True
                else:
                    # The admin took it out of the filters: that is an instruction, not a doubt.
                    await self._remove_repo(external_id)
                    if missing is not None:
                        missing.pop(external_id, None)
        finally:
            if missing is not None and missing != before:  # once per pass, not once per repository
                await self._save_missing(missing)
        if hidden and notify is not None:
            self.hidden_names = {n.lower() for n, _ in hidden}
            shown = set(sorted({n for n, _ in hidden})[:MAX_LISTED])  # the names the heading lists
            by_date: dict[str, list[str]] = {}
            for n, d in sorted((h for h in hidden if h[0] in shown), key=lambda h: h[1]):
                key = "a date not known yet" if d == _DEADLINE_UNKNOWN else datetime.fromtimestamp(
                    d / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
                by_date.setdefault(key, []).append(n)
            when = next(iter(by_date)) if len(by_date) == 1 else "; ".join(
                f"{date} ({listed(names)})" for date, names in by_date.items())
            notify(
                f"GitHub answers 404 for {listed([n for n, _ in hidden])} (deleted, or the connected account lost "
                f"access). PipesHub hid them and will delete their records on {when} unless they come back."
            )
        return not kept

    async def _hide_or_remove(self, repo_id: str, missing: dict[str, int] | None) -> int | None:
        """Hide a repository GitHub answers 404 for, and remove it once it has been missing for the
        grace period. Returns when it will be removed (``_DEADLINE_UNKNOWN`` without a readable marker),
        or None when it was removed now.
        ``missing`` None: the marker could not be read, so the repository is hidden and kept."""
        now = get_epoch_timestamp_in_ms()
        if not self.hides_by_grants or await self._processor.skips_permission_writes(self._connector_id):
            # An app-level connector, or an unlicensed one (read whole by its creator, grants not
            # written): hiding takes nobody's access away, so remove it now, as before the grace period.
            await self._remove_repo(repo_id)
            if missing is not None:
                missing.pop(repo_id, None)
            return None
        if missing is None:
            delete_at = _DEADLINE_UNKNOWN
        else:
            delete_at = missing.setdefault(repo_id, now) + MISSING_REPO_GRACE_MS
            if now >= delete_at:
                await self._remove_repo(repo_id)
                del missing[repo_id]
                return None
        # Withdrawn on every pass, not only the first: a sync that ran while the marker could not be
        # read or written may have restored the grants.
        group = await self._processor.get_record_group_by_external_id(self._connector_id, repo_id)
        if group is not None:
            await self._processor.on_new_record_groups([(group, [])])
        await self._keep_through_full_sync(repo_id)
        if delete_at == _DEADLINE_UNKNOWN:
            self._logger.warning("GitHub repository id=%s answers 404; hidden, deletion date unknown", repo_id)
            return delete_at
        date = datetime.fromtimestamp(delete_at / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        self._logger.warning("GitHub repository id=%s answers 404; hidden until %s", repo_id, date)
        return delete_at

    async def _keep_through_full_sync(self, repo_id: str) -> None:
        """A full sync unlinks what it did not write; a hidden repository's records stay."""
        p, conn = self._processor, self._connector_id
        if not p.full_sync_running(conn):
            return
        try:
            for group_id in (repo_id, *(f"{repo_id}{s}" for s in REPO_CHILD_GROUP_SUFFIXES)):
                await p.note_kept_record_group(conn, group_id)
                after_key: str | None = None
                while True:
                    page = await p.get_records_in_record_group(
                        conn, group_id, _KEEP_PAGE, after_key, visibility=RecordVisibility.ALL)
                    # Read through the repository noted above, which holds an access limit while it keeps grants.
                    p.note_kept_records(conn, [r.id for r in page], access_read=True)
                    if len(page) < _KEEP_PAGE:
                        break
                    after_key = page[-1].id
        except Exception as e:
            p.note_full_sync_gap(conn)  # nothing this full sync did not write may be unlinked
            self._logger.warning("Could not keep the records of hidden repository id=%s: %s", repo_id, e)

    async def _read_missing(self) -> dict[str, int]:
        data = await self._sync_point.read_sync_point(_MISSING_KEY)  # a failed read raises; remove_out_of_scope then withdraws access only
        return {str(k): int(v) for k, v in json.loads(data.get("repos") or "{}").items()}

    async def _save_missing(self, missing: dict[str, int]) -> None:
        if missing:
            await self._sync_point.update_sync_point(
                _MISSING_KEY, {"keepOnFullSync": True, "repos": json.dumps(missing, sort_keys=True)})
        else:
            await self._sync_point.delete_sync_point(_MISSING_KEY)

    async def remove_empty_orgs(self, org_ids: set[int]) -> None:
        """Remove org groups no repository in scope belongs to.

        Called only after every repository synced: deleting an org group takes the
        groups still under it, and a repository transferred to another org is moved
        under its new org only when it syncs.
        """
        for external_id in sorted(await self._stored_groups()):
            if external_id.startswith("org-") and external_id[4:].isdigit() and int(external_id[4:]) not in org_ids:
                await self._processor.on_record_group_deleted(external_id, self._connector_id)

    async def _stored_groups(self) -> dict[str, str]:
        """External group id -> stored name."""
        groups = await self._processor.get_nodes_by_filters(
            CollectionNames.RECORD_GROUPS.value, {"connectorId": self._connector_id}
        )
        # A group kept for the trash is already marked gone; the purge removes it.
        return {str(g.get("externalGroupId") or ""): str(g.get("groupName") or "")
                for g in groups if not g.get("isDeletedAtSource")}

    async def _remove_repo(self, repo_id: str) -> None:
        removed = 0
        for suffix in REPO_CHILD_GROUP_SUFFIXES:
            removed += await self._remover.remove_group(f"{repo_id}{suffix}")
            # A repository that comes back must be read from the start, not from the
            # watermark it had when it left.
            await self._sync_point.delete_sync_point(
                generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, f"{repo_id}{suffix}", "")
            )
        removed += await self._remover.remove_group(repo_id)
        if self.on_repo_removed is not None:
            await self.on_repo_removed(repo_id)
        self._logger.info(
            "GitHub repository id=%s left the sync's scope; removed it and %s record(s)", repo_id, removed
        )
