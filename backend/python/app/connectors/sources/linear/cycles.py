"""A Linear team's cycles as ITERATION records in the team's record group.

One paginated listing per team per run; issues keep naming their cycle in their
own ``iterations`` list, so no issue costs a call. Linear leaves archived cycles
out of the listing, so a cycle archived or deleted there is withdrawn once a
listing read to the end no longer has it.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from app.connectors.core.work_periods import (
    ACTIVE,
    CLOSED,
    FUTURE,
    WorkPeriod,
    WorkPeriodSaveStats,
    save_work_periods,
    withdraw_unlisted_work_periods,
    work_period_state_category,
)
from app.models.entities import RecordType

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from app.config.constants.arangodb import Connectors
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.sync_point.sync_point import SyncPoint
    from app.connectors.sources.linear.api_gateway import LinearGateway
    from app.models.entities import RecordGroup

CYCLES_PAGE_SIZE = 100


def cycle_external_id(cycle_id: str) -> str:
    return f"linear-cycle-{cycle_id}"


def cycles_sync_point_key(team_id: str) -> str:
    return f"team_cycles_{team_id}"


def _epoch_ms(value: object) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def cycle_name(cycle: dict[str, Any] | None) -> str | None:
    """A cycle as Linear's UI names it: its own name, else "Cycle <number>"."""
    if not cycle:
        return None
    if name := (cycle.get("name") or "").strip():
        return name
    number = cycle.get("number")
    if number is None:
        return None
    return f"Cycle {int(number) if float(number).is_integer() else number}"


def cycle_status(cycle: dict[str, Any], now_ms: int) -> str:
    """Linear's own flags first; the dates decide only when the listing had none."""
    if cycle.get("completedAt") or cycle.get("isPast"):
        return CLOSED
    if cycle.get("isActive"):
        return ACTIVE
    if cycle.get("isFuture"):
        return FUTURE
    starts, ends = _epoch_ms(cycle.get("startsAt")), _epoch_ms(cycle.get("endsAt"))
    if ends is not None and ends <= now_ms:
        return CLOSED
    if starts is not None and starts <= now_ms:
        return ACTIVE
    return FUTURE


def cycle_period(cycle: dict[str, Any], now_ms: int) -> WorkPeriod | None:
    """The iteration a listed cycle stands for; None when it has no id or name."""
    cycle_id, name = cycle.get("id"), cycle_name(cycle)
    if not cycle_id or not name:
        return None
    status = cycle_status(cycle, now_ms)
    return WorkPeriod(
        external_id=cycle_external_id(str(cycle_id)),
        record_type=RecordType.ITERATION,
        name=name,
        status=status,
        state_category=work_period_state_category(status),
        start_date=_epoch_ms(cycle.get("startsAt")),
        target_date=_epoch_ms(cycle.get("endsAt")),
        completed_at=_epoch_ms(cycle.get("completedAt")),
        source_created_at=_epoch_ms(cycle.get("createdAt")),
        source_updated_at=_epoch_ms(cycle.get("updatedAt")),
    )


async def sync_team_cycles(
    api: LinearGateway,
    processor: DataSourceEntitiesProcessor,
    sync_point: SyncPoint,
    team: RecordGroup,
    *,
    connector_name: Connectors,
    connector_id: str,
    now_ms: int,
    in_scope: Callable[[WorkPeriod], bool],
    indexing_off: bool = False,
    synced_team_ids: Collection[str] = (),
) -> WorkPeriodSaveStats:
    """List the team's cycles to the end, write the changed ones and withdraw the gone ones.
    ``indexing_off``: the connector's indexing filter leaves the team's issues out, and so these.

    As for issues, Linear's team filter may also return the cycles of the team's sub-teams. Those are not this team's
    to show. One of a synced sub-team is written with that team, so it is not gone either.

    A listing that fails raises before anything is written or withdrawn.
    """
    team_id = team.external_group_id
    cycles = await api.all_nodes(
        "teamCycles", ["cycles"], {"filter": {"team": {"id": {"eq": team_id}}}}, page_size=CYCLES_PAGE_SIZE,
    )
    periods: list[WorkPeriod] = []
    of_sub_teams: list[WorkPeriod] = []
    for cycle in cycles:
        period = cycle_period(cycle, now_ms)
        if period is None or not in_scope(period):
            continue
        if (of_team := (cycle.get("team") or {}).get("id")) in (None, team_id):
            periods.append(period)
        elif of_team in synced_team_ids:
            of_sub_teams.append(period)
    stats = await save_work_periods(
        processor, periods, connector_name=connector_name, connector_id=connector_id,
        group_external_id=team_id, group_type=team.group_type, indexing_off=indexing_off,
    )
    await withdraw_unlisted_work_periods(
        processor, sync_point, cycles_sync_point_key(team_id), [p.external_id for p in (*periods, *of_sub_teams)],
        connector_id=connector_id,
    )
    return stats


__all__ = [
    "CYCLES_PAGE_SIZE", "cycle_external_id", "cycle_name", "cycle_period", "cycle_status", "cycles_sync_point_key",
    "sync_team_cycles",
]
