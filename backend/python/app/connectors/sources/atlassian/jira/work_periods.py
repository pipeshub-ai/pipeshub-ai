"""A Jira project's versions and sprints as RELEASE and ITERATION records.

Shared by the Jira Cloud and Data Center connectors. Versions come from one
versions call per project per run, which lists every version, so a version gone
from it is withdrawn. Sprints come from the sprint objects the issue search
already returns (``work_fields.sprints_of``): the agile board API needs OAuth
scopes the Cloud app is not granted, and the issue payloads cost no call. They
are never a complete listing, so a sprint is never withdrawn, and a full sync
keeps the project's stored sprints its issues no longer name; a sprint goes with
its project. A sprint the account can see only through another project's board is
still filed in the project of the issue that names it, with that project's
audience, so its id carries the project id: one sprint shared by two projects'
boards is one record in each.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from app.connectors.core.work_periods import (
    ARCHIVED,
    RELEASED,
    UNRELEASED,
    WorkPeriod,
    keep_stored_work_periods,
    save_work_periods,
    withdraw_unlisted_work_periods,
    work_period_state_category,
)
from app.connectors.sources.atlassian.jira.work_fields import (
    WorkFieldIds,
    sprint_external_id,
    sprints_of,
)
from app.models.entities import RecordGroupType, RecordType

if TYPE_CHECKING:
    from logging import Logger

    from app.config.constants.arangodb import Connectors
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.sync_point.sync_point import SyncPoint


def version_external_id(version_id: object) -> str:
    return f"jira-version-{version_id}"


def versions_sync_point_key(project_id: str) -> str:
    return f"versions_{project_id}"


def _epoch_ms(value: object) -> int | None:
    """A Jira date or date-time as epoch ms; a bare date is midnight UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def version_period(version: dict[str, Any], *, project_key: str, site_url: str | None) -> WorkPeriod | None:
    """One version of GET /project/{id}/versions; None when it has no id or name."""
    version_id, name = version.get("id"), (version.get("name") or "").strip()
    if not version_id or not name:
        return None
    released = bool(version.get("released"))
    status = ARCHIVED if version.get("archived") else RELEASED if released else UNRELEASED
    release_date = _epoch_ms(version.get("releaseDate"))
    return WorkPeriod(
        external_id=version_external_id(version_id),
        record_type=RecordType.RELEASE,
        name=name,
        status=status,
        state_category=work_period_state_category(status, released=released),
        start_date=_epoch_ms(version.get("startDate")),
        target_date=release_date,
        # Jira keeps only the planned release day, which the release is set to when it ships.
        completed_at=release_date if released else None,
        weburl=f"{site_url.rstrip('/')}/projects/{project_key}/versions/{version_id}" if site_url else None,
    )


def version_periods(versions: object, *, project_key: str, site_url: str | None) -> list[WorkPeriod] | None:
    """Every version in the answer; None when it is not a list of versions that can all be
    read (a failed read). The list decides which stored versions are withdrawn, so one
    entry that cannot be read makes the whole listing unknown, never shorter."""
    if not isinstance(versions, list):
        return None
    periods = [
        version_period(v, project_key=project_key, site_url=site_url) if isinstance(v, dict) else None
        for v in versions
    ]
    return None if any(p is None for p in periods) else periods  # type: ignore[return-value]


def sprint_period(sprint: dict[str, Any], project_id: str) -> WorkPeriod | None:
    sprint_id, name = sprint.get("id"), (sprint.get("name") or "").strip()
    if not sprint_id or not name:
        return None
    state = str(sprint.get("state") or "").strip().lower() or None
    return WorkPeriod(
        external_id=sprint_external_id(project_id, sprint_id),
        record_type=RecordType.ITERATION,
        name=name,
        status=state,
        state_category=work_period_state_category(state),
        start_date=_epoch_ms(sprint.get("startDate")),
        target_date=_epoch_ms(sprint.get("endDate")),
        completed_at=_epoch_ms(sprint.get("completeDate")),
    )


class SprintsSeen:
    """The sprints the issues read this run name, per project, saved once the project is done."""

    def __init__(self) -> None:
        self._by_project: dict[str, dict[str, WorkPeriod]] = {}

    def note(self, project_id: str, fields: object, ids: WorkFieldIds | None) -> None:
        if not ids or not isinstance(fields, dict):
            return
        seen = self._by_project.setdefault(project_id, {})
        for field_id in ids.sprint:
            for sprint in sprints_of(fields.get(field_id)):
                period = sprint_period(sprint, project_id)
                if period is not None:
                    seen[period.external_id] = period

    def pop(self, project_id: str) -> list[WorkPeriod]:
        return list(self._by_project.pop(project_id, {}).values())

    def clear(self) -> None:
        self._by_project.clear()


async def save_project_work_periods(
    processor: DataSourceEntitiesProcessor,
    sync_point: SyncPoint,
    logger: Logger,
    *,
    connector_name: Connectors,
    connector_id: str,
    project_id: str,
    project_key: str,
    versions: list[WorkPeriod] | None,
    sprints: list[WorkPeriod],
    indexing_off: bool = False,
) -> None:
    """Save a project's versions and sprints. ``indexing_off``: the connector's indexing
    filter leaves the project's issues out, and so these. ``versions`` None means the read failed,
    so they stay as stored. A failure here is logged, never raised: the issue sync
    of the project has already run and must not be failed by them. A keep that
    fails marks the full sync incomplete (``keep_stored_work_periods``), so its
    unlink leaves the project's periods alone."""
    common = {
        "connector_name": connector_name, "connector_id": connector_id, "group_external_id": project_id,
        "group_type": RecordGroupType.PROJECT, "indexing_off": indexing_off,
    }
    if sprints:
        try:
            stats = await save_work_periods(processor, sprints, **common)
            logger.debug("Sprints of %s: %d new, %d updated, %d unchanged",
                         project_key, stats.new, stats.updated, stats.unchanged)
        except Exception as e:
            logger.warning("Could not save the sprints of project %s (%s)", project_key, type(e).__name__)
    # Even after a failed save: no issue read this run may name an older sprint, and it stays with its project.
    await _keep(processor, None, None, logger, connector_id, project_id, project_key, RecordType.ITERATION)
    if versions is not None:
        try:
            stats = await save_work_periods(processor, versions, **common)
            removed = await withdraw_unlisted_work_periods(
                processor, sync_point, versions_sync_point_key(project_id),
                [p.external_id for p in versions], connector_id=connector_id,
            )
            logger.debug("Versions of %s: %d new, %d updated, %d unchanged, %d removed",
                         project_key, stats.new, stats.updated, stats.unchanged, removed)
            return
        except Exception as e:
            logger.warning("Could not save the versions of project %s (%s)", project_key, type(e).__name__)
    await _keep(
        processor, sync_point, versions_sync_point_key(project_id), logger, connector_id, project_id, project_key,
        RecordType.RELEASE,
    )


async def _keep(
    processor: DataSourceEntitiesProcessor,
    sync_point: SyncPoint | None,
    key: str | None,
    logger: Logger,
    connector_id: str,
    project_id: str,
    project_key: str,
    record_type: RecordType,
) -> None:
    try:
        await keep_stored_work_periods(
            processor, sync_point, key, connector_id=connector_id, group_external_id=project_id,
            record_type=record_type,
        )
    except Exception as e:
        kind = "sprints" if record_type is RecordType.ITERATION else "versions"
        logger.warning("Could not keep the stored %s of project %s (%s)", kind, project_key, type(e).__name__)

__all__ = [
    "SprintsSeen",
    "save_project_work_periods",
    "sprint_external_id",
    "sprint_period",
    "version_external_id",
    "version_period",
    "version_periods",
    "versions_sync_point_key",
]
