"""A project feature turned off in GitLab: its content leaves PipesHub in the same run.

GitLab says what a project's repository, issues and merge requests features allow in the
project payload the run already reads (``repository_access_level``, ``issues_access_level``,
``merge_requests_access_level``: ``enabled``, ``private`` or ``disabled``). A feature that
reads ``disabled`` is hidden from every member, so what was synced from it is removed (to the
trash, as for any other deletion at the source) and its checkpoints are dropped; turning it on
again lists it from scratch. That answer is positive evidence from a successful project
read, not an absence, so one read is enough.

A part that is only unreadable (the level is missing from the payload, or GitLab answers
403 for the listing while the feature is not ``disabled``) is not removed: its stored
content is kept and the admin is told on every run.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.services.notification.types import (
    NotificationOutcome,
    NotificationSeverity,
    NotificationType,
)
from app.utils import error_class

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.connector import GitLabConnector

DISABLED = "disabled"
REPOSITORY = "repository"
ISSUES = "issues"
MERGE_REQUESTS = "merge requests"

# Sync points a part owns, as ``{project_id}{suffix}``. Milestones and iterations are not listed:
# GitLab keeps them while either issues or merge requests is on.
_CHECKPOINTS = {
    REPOSITORY: ("-code-repository",),
    ISSUES: ("-work-items", "-confidential-work-items", "-work-items-deletion-check"),
    MERGE_REQUESTS: ("-merge-requests", "-merge-requests-deletion-check"),
}
_ABSENT = object()


def _level(value: object) -> str | None:
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


class FeatureStates:
    """The states of one project's features as its payload gave them (None: not given)."""

    def __init__(self, project: object) -> None:
        self.repository = _level(getattr(project, "repository_access_level", None))
        self.issues = _level(getattr(project, "issues_access_level", None))
        self.merge_requests = _level(getattr(project, "merge_requests_access_level", None))

    def disabled(self) -> set[str]:
        return {
            part for part, level in
            ((REPOSITORY, self.repository), (ISSUES, self.issues), (MERGE_REQUESTS, self.merge_requests))
            if level == DISABLED
        }


def _flag_key(project_id: int, part: str) -> str:
    return generate_record_sync_point_key(Connectors.GITLAB.value, f"{project_id}-feature-off:{part}", "")


class ProjectFeatures:
    """Removes the content of a feature GitLab has turned off, and keeps what it cannot read."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger
        self._unannounced: set[tuple[int, str]] = set()

    async def apply(self, project: Any, project_path: str) -> set[str]:  # noqa: ANN401
        """Remove the content of every disabled feature of the project; returns those parts so the caller
        skips their steps (also a part whose removal failed: its step has nothing to read, and the sync
        problem says the next run tries again).

        While a part reads ``disabled`` the removal runs every run: it is idempotent and finds nothing once
        the content is gone, so a flag that could not be read, or one left behind, never skips it. The
        flag only records that the notice was sent."""
        disabled = FeatureStates(project).disabled()
        for part in (REPOSITORY, ISSUES, MERGE_REQUESTS):
            try:
                if part in disabled:
                    await self._remove_and_announce(part, project, project_path)
                else:
                    await self._clear_flag(part, int(project.id))
            except ReconnectRequiredError:
                raise
            except Exception as e:
                # Nothing is reported as removed: no flag, no notice, and the next run tries again.
                error_class.log_failure(self.logger, "gitlab.feature_removal_failed" if part in disabled else
                                        "gitlab.feature_flag_clear_failed", e, level=logging.ERROR,
                                        include_error_text=False, part=part, project_id=int(project.id))
                self.c.note_sync_problem(
                    f"the {part} of project {project_path}: turned off in GitLab, but its content could not be removed from "
                    "PipesHub; the next sync tries again" if part in disabled else
                    f"the {part} of project {project_path}: could not record that it is turned on again; the next sync "
                    "tries again"
                )
        return disabled

    async def _clear_flag(self, part: str, project_id: int) -> None:
        """The part is on: forget that it was removed, so the next removal announces itself."""
        flag = _flag_key(project_id, part)
        self._unannounced.discard((project_id, part))
        if await self._was_removed(flag):
            await self.c.record_sync_point.delete_sync_point(flag)

    async def _was_removed(self, flag: str) -> bool:
        """Whether the flag says the removal was finished. A flag that cannot be read says no: it only
        decides whether the checkpoints are deleted again, never whether the removal runs."""
        try:
            return bool((await self.c.record_sync_point.read_sync_point(flag) or {}).get("removed"))
        except Exception:
            return False

    async def _remove_and_announce(self, part: str, project: Any, project_path: str) -> None:  # noqa: ANN401
        c = self.c
        project_id = int(project.id)
        flag = _flag_key(project_id, part)
        was_removed = await self._was_removed(flag)

        async def before_removing(stored: int) -> None:
            if stored:
                # Kept in memory until the notice is sent, so a removal cut short that a later run finishes
                # (with nothing left to count) is still announced once.
                self._unannounced.add((project_id, part))
            if stored or not was_removed:
                # Checkpoints first: a removal cut short, then the part turned back on, lists it in full.
                for suffix in _CHECKPOINTS[part]:
                    await c.record_sync_point.delete_sync_point(
                        generate_record_sync_point_key(Connectors.GITLAB.value, f"{project_id}{suffix}", ""))

        if part == REPOSITORY:
            await c.repos.remove_code(project_id, before_removing)
        elif part == ISSUES:
            await c.deleted_issues.remove_all(project_id, before_removing)
        else:
            await c.deleted_merge_requests.remove_all(project_id, before_removing)
        # Notice before the flag write: a failed write then cannot hold the notice back past a restart.
        if (project_id, part) in self._unannounced and await self._announce(part, project_path):
            self._unannounced.discard((project_id, part))
        if not was_removed:
            await c.record_sync_point.update_sync_point(flag, {"removed": True})

    async def _announce(self, part: str, project_path: str) -> bool:
        """One information notice per removal; it is not a sync problem, so the run still counts as complete.
        False when the broker did not take it: the notice stays pending and the next run sends it again."""
        c = self.c
        try:
            outcome = await c.notify_and_wait(
                type=NotificationType.CONNECTOR_INFO,
                severity=NotificationSeverity.INFO,
                title=c._notification_title("content removed"),
                message=f"The {part} of project {project_path} was removed from PipesHub: it is turned off in GitLab.",
            )
        except Exception as e:
            error_class.log_failure(self.logger, "gitlab.feature_notice_failed", e, level=logging.WARNING,
                                    include_error_text=False, part=part, project=project_path)
            return False
        # SKIPPED (no notification service) cannot change on a retry; SUPPRESSED means it went out recently.
        return outcome is not NotificationOutcome.FAILED

    async def sync_code(self, project: Any, project_path: str) -> None:  # noqa: ANN401
        """Sync the code of a project whose repository is not turned off."""
        c = self.c
        project_id = int(project.id)
        branch = getattr(project, "default_branch", _ABSENT)
        if branch is _ABSENT:
            # GitLab leaves the default branch out for a caller that cannot read the repository. That says
            # nothing about the code: what was synced stays, and the admin is told every run.
            await c.repos._keep_stored_code(project_id, project_path)
            c.note_sync_problem(
                f"code of project {project_path}: the connected account cannot read the repository (it needs "
                "Reporter or higher, or the repository is private); its content is kept as last synced"
            )
            return
        await c.repos.run(project_id, project_path, branch)
