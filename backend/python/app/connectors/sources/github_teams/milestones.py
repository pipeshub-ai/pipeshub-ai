"""A repository's milestones as RELEASE records in its issues container.

One listing per repository per sync (every milestone, open and closed), so no
issue costs a call. Issues keep naming their milestone in their own field.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.registry.filters import IndexingFilterKey
from app.connectors.core.work_periods import (
    RELEASED,
    UNRELEASED,
    WorkPeriod,
    keep_stored_work_periods,
    save_work_periods,
    withdraw_unlisted_work_periods,
    work_period_state_category,
)
from app.models.entities import RecordGroupType, RecordType
from app.utils.error_class import log_skipped_part

if TYPE_CHECKING:
    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
    from app.sources.external.github.github_async import GhObject


def milestone_external_id(milestone_id: object) -> str:
    """Milestone ids are global on GitHub; numbers repeat across repositories."""
    return f"github-milestone-{milestone_id}"


def _epoch_ms(value: object) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _calendar_day_ms(value: object) -> int | None:
    """GitHub stores a due date as a moment in the repository owner's zone (07:00Z
    for a Pacific owner); the day it names is the date part, kept as midnight UTC."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        day = datetime.strptime(value[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(day.timestamp() * 1000)


def milestone_period(raw: dict[str, Any]) -> WorkPeriod | None:
    """The release one milestone payload describes; None without an id or title."""
    milestone_id, title = raw.get("id"), raw.get("title")
    if milestone_id is None or not isinstance(title, str) or not title.strip():
        return None
    closed = str(raw.get("state") or "").lower() == "closed"
    status = RELEASED if closed else UNRELEASED
    return WorkPeriod(
        external_id=milestone_external_id(milestone_id),
        record_type=RecordType.RELEASE,
        name=title.strip(),
        status=status,
        state_category=work_period_state_category(status),
        target_date=_calendar_day_ms(raw.get("due_on")),
        completed_at=_epoch_ms(raw.get("closed_at")) if closed else None,
        weburl=raw.get("html_url") or None,
        source_created_at=_epoch_ms(raw.get("created_at")),
        source_updated_at=_epoch_ms(raw.get("updated_at")),
    )


class MilestonesSync:
    """Milestones of one repository at a time, for ``GitHubTeamsConnector``."""

    def __init__(self, connector: GitHubTeamsConnector) -> None:
        self.c = connector
        self.logger = connector.logger

    @staticmethod
    def _listing_key(repo_id: object) -> str:
        return generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, f"{repo_id}-milestones", "")

    async def sync_milestones(self, repo: GhObject) -> bool:
        """Store the repository's milestones and delete the ones GitHub no longer lists.

        A failed listing is logged and stores and deletes nothing; it never holds up the
        issues, which carry their milestone's name either way.
        """
        c = self.c
        group_id = f"{repo.id}-work-items"
        # Listed even when the repository's issues are off: pull requests keep their milestones.
        res = await c.runtime.ds_call(c.data_source.list_milestones, repo.owner.login, repo.name)
        if not res.success or not isinstance(res.data, list):
            self.logger.warning(
                "Could not list the milestones of %s; they stay as stored: %s",
                getattr(repo, "full_name", repo.id), res.error,
            )
            await keep_stored_work_periods(
                c.data_entities_processor, c.record_sync_point, self._listing_key(repo.id),
                connector_id=c.connector_id, group_external_id=group_id, record_type=RecordType.RELEASE,
            )
            return True
        raws = [m._rawData if hasattr(m, "_rawData") else m for m in res.data]
        periods = [p for p in (milestone_period(raw) for raw in raws if isinstance(raw, dict)) if p]
        try:
            if periods:
                stats = await save_work_periods(
                    c.data_entities_processor, periods,
                    connector_name=Connectors(c.connector_name), connector_id=c.connector_id,
                    group_external_id=group_id, group_type=RecordGroupType.PROJECT,
                    indexing_off=bool(c.indexing_filters) and not c.indexing_filters.is_enabled(IndexingFilterKey.ISSUES),
                )
                self.logger.info(
                    "Milestones of %s: %s new, %s updated, %s unchanged",
                    getattr(repo, "full_name", repo.id), stats.new, stats.updated, stats.unchanged,
                )
            await withdraw_unlisted_work_periods(
                c.data_entities_processor, c.record_sync_point, self._listing_key(repo.id),
                [p.external_id for p in periods], connector_id=c.connector_id,
            )
        except Exception as e:
            log_skipped_part(self.logger, e, "Could not store the milestones of %s: %s",
                              getattr(repo, "full_name", repo.id), e)
            return False
        return True
