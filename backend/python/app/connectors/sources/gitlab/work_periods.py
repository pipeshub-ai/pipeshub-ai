"""GitLab milestones as RELEASE records and iterations as ITERATION records.

Each lives in the project's work-items group, the container of the project's
ordinary issues, so it has exactly their audience. A milestone of one of the
project's groups, and every iteration (iterations belong to groups), is
stored once per project that lists it: one record shared by several projects
would need the union of their audiences, which no single container has. A
ticket keeps naming its milestone and iteration by title.

Cost: one listing per project per kind per run (milestones with their groups'
ones, iterations), nothing per issue.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.registry.filters import IndexingFilterKey
from app.connectors.core.work_periods import (
    ACTIVE,
    CLOSED,
    FUTURE,
    RELEASED,
    UNRELEASED,
    WorkPeriod,
    keep_stored_work_periods,
    save_work_periods,
    withdraw_unlisted_work_periods,
    work_period_state_category,
)
from app.models.entities import RecordGroupType, RecordType
from app.utils.time_conversion import datetime_to_epoch_ms, parse_timestamp

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.sources.gitlab.connector import GitLabConnector
    from app.sources.client.gitlab.gitlab import GitLabResponse

# Sync point suffixes holding each project's last complete listing; removed with the project.
MILESTONES_SUFFIX = "-milestones"
ITERATIONS_SUFFIX = "-iterations"
# REST answers an iteration's state as 1/2/3 on some versions and as a word on others.
_ITERATION_STATE: dict[object, str] = {
    1: FUTURE, 2: ACTIVE, 3: CLOSED,
    "upcoming": FUTURE, "opened": FUTURE, "current": ACTIVE, "started": ACTIVE, "closed": CLOSED,
}
_REFUSED = (403, 404)


def _fields(item: object) -> dict[str, Any]:
    attributes = getattr(item, "attributes", item)
    return attributes if isinstance(attributes, dict) else {}


def _day(value: object) -> int | None:
    """A calendar date ("2026-06-10"), stored as midnight UTC."""
    return datetime_to_epoch_ms(value, "%Y-%m-%d") if isinstance(value, str) and value else None


def _moment(value: object) -> int | None:
    try:
        return parse_timestamp(value) if isinstance(value, str) and value else None
    except (TypeError, ValueError):
        return None


def milestone_period(milestone: dict[str, Any], project_id: int) -> WorkPeriod | None:
    """None for a milestone without an id or title."""
    milestone_id, title = milestone.get("id"), (milestone.get("title") or "").strip()
    if milestone_id is None or not title:
        return None
    closed = milestone.get("state") == "closed"
    status = RELEASED if closed else UNRELEASED
    # A group's milestone is listed by each of its projects; see the module docstring. Its
    # group_id says so: python-gitlab adds the listing project's project_id to every item.
    owned = milestone.get("group_id") is None
    return WorkPeriod(
        external_id=f"gitlab-milestone-{milestone_id}" if owned else f"gitlab-milestone-{milestone_id}-p{project_id}",
        record_type=RecordType.RELEASE,
        name=title,
        status=status,
        state_category=work_period_state_category(status),
        start_date=_day(milestone.get("start_date")),
        target_date=_day(milestone.get("due_date")),
        # GitLab keeps no close time for a milestone; updated_at moves on any later edit,
        # so it would be a wrong date, not an approximate one.
        completed_at=None,
        weburl=milestone.get("web_url") or None,
        source_created_at=_moment(milestone.get("created_at")),
        source_updated_at=_moment(milestone.get("updated_at")),
    )


def iteration_name(iteration: object) -> str | None:
    """An iteration's name as GitLab shows it: its title, else, for one from a cadence,
    which may have none, its sequence. The ITERATION record and the tickets that name
    the iteration use this one name, so a query by it finds both."""
    if not isinstance(iteration, dict):
        return None
    title = iteration.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    sequence = iteration.get("sequence")
    return f"Iteration {sequence}" if sequence is not None else None


def iteration_period(iteration: dict[str, Any], project_id: int) -> WorkPeriod | None:
    """None for an iteration without an id or a name (``iteration_name``)."""
    iteration_id = iteration.get("id")
    if iteration_id is None:
        return None
    name = iteration_name(iteration)
    if not name:
        return None
    status = _ITERATION_STATE.get(iteration.get("state"))
    return WorkPeriod(
        external_id=f"gitlab-iteration-{iteration_id}-p{project_id}",
        record_type=RecordType.ITERATION,
        name=name,
        status=status,
        state_category=work_period_state_category(status),
        start_date=_day(iteration.get("start_date")),
        target_date=_day(iteration.get("due_date")),
        weburl=iteration.get("web_url") or None,
        source_created_at=_moment(iteration.get("created_at")),
        source_updated_at=_moment(iteration.get("updated_at")),
    )


class WorkPeriodsSync:
    """Milestones and iterations of one project at a time, for ``GitLabConnector``."""

    def __init__(self, connector: GitLabConnector) -> None:
        self.c = connector
        self.logger = connector.logger

    def _key(self, project_id: int, suffix: str) -> str:
        return generate_record_sync_point_key(Connectors.GITLAB.value, f"{project_id}{suffix}", "")

    async def sync_project(self, project_id: int) -> None:
        """Never raises for a failed listing: the issues are synced already, and the
        stored records stay as they are until a listing is read in full."""
        c = self.c
        if not c.data_source:
            return
        await self._sync_kind(
            project_id, "milestones", c.data_source.list_project_milestones, milestone_period, MILESTONES_SUFFIX,
            RecordType.RELEASE, refused_is_not_a_gap=False,
        )
        await self._sync_kind(
            project_id, "iterations", c.data_source.list_project_iterations, iteration_period, ITERATIONS_SUFFIX,
            RecordType.ITERATION, refused_is_not_a_gap=True,
        )

    async def _sync_kind(
        self,
        project_id: int,
        kind: str,
        method: Callable[..., GitLabResponse],
        to_period: Callable[[dict[str, Any], int], WorkPeriod | None],
        suffix: str,
        record_type: RecordType,
        *,
        refused_is_not_a_gap: bool,
    ) -> None:
        c = self.c
        res = await c.runtime.ds_call(method, project_id=project_id)
        if not res.success:
            if refused_is_not_a_gap and res.status_code in _REFUSED:
                # Iterations need GitLab Premium: a refusal is not a gap in the sync, but it
                # does not say the stored ones are gone either (a lapsed tier, a narrowed
                # token), so they stay until a listing is read.
                self.logger.info("GitLab refused the %s of project %s; they stay as stored", kind, project_id)
            else:
                c.note_failed_read(f"{kind} of project {project_id}", res)
            await self._keep_stored(project_id, kind, suffix, record_type)
            return
        items = list(res.data or [])
        periods = [p for p in (to_period(_fields(item), project_id) for item in items) if p is not None]
        try:
            stats = await save_work_periods(
                c.data_entities_processor, periods,
                connector_name=c.connector_name, connector_id=c.connector_id,
                group_external_id=f"{project_id}-work-items", group_type=RecordGroupType.PROJECT,
                indexing_off=bool(c.indexing_filters) and not c.indexing_filters.is_enabled(IndexingFilterKey.ISSUES),
            )
            removed = await withdraw_unlisted_work_periods(
                c.data_entities_processor, c.record_sync_point, self._key(project_id, suffix),
                [p.external_id for p in periods], connector_id=c.connector_id,
            )
        except Exception as e:
            self.logger.warning("Could not store the %s of project %s: %s", kind, project_id, e)
            c.note_sync_problem(f"{kind} of project {project_id}: {e}")
            return
        self.logger.info(
            "GitLab project %s %s: %d new, %d updated, %d unchanged, %d removed",
            project_id, kind, stats.new, stats.updated, stats.unchanged, removed,
        )

    async def _keep_stored(self, project_id: int, kind: str, suffix: str, record_type: RecordType) -> None:
        c = self.c
        try:
            await keep_stored_work_periods(
                c.data_entities_processor, c.record_sync_point, self._key(project_id, suffix),
                connector_id=c.connector_id, group_external_id=f"{project_id}-work-items", record_type=record_type,
            )
        except Exception as e:
            # A refused or 403/404 listing is not a gap by itself; a keep that failed is, or the run's
            # unlink would take the stored periods' links.
            self.logger.warning("Could not keep the stored %s of project %s (%s)", kind, project_id, type(e).__name__)
            c.note_sync_problem(f"stored {kind} of project {project_id}")
