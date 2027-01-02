"""The connections a schedule writes through, as a classic turn knows them: Node sends them with the turn the schedule
fired. A turn keeps none on the schedule: Node does, when the owner allows the card in the app."""

from __future__ import annotations

from app.schedules.arguments import ScheduleUnavailable


class ClassicScheduleConnections:
    """``ScheduleConnections`` of one schedule, for the request's own person."""

    def __init__(self, held: object) -> None:
        self._held = held

    async def read(self) -> dict[str, str] | None:
        if not isinstance(self._held, dict):
            raise ScheduleUnavailable("the turn did not say which connections the schedule holds")
        return {str(app): str(instance) for app, instance in self._held.items()}

    async def keep(self, app: str, instance_id: str) -> str:
        return instance_id  # for this run only
