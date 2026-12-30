"""The PostgreSQL provider reads a team's owners and who of them is active in one statement."""

from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.graph_db.postgres.provider import PostgresGraphProvider

ORG = "app.services.graph_db.postgres.permissions.current_org_id"


class _Accounts:
    """A transaction in which the owner ``b`` is activated and the owner ``a`` deactivated after the first read of the team's people."""

    def __init__(self) -> None:
        self.active = {"a": True, "b": False, "c": True}
        self.roles = {"a": "OWNER", "b": "OWNER", "c": "READER"}

    async def fetchrow(self, sql: str, *args: object) -> None:
        return None

    async def fetch(self, sql: str, org: str, team_id: str, user_ids: list[str]) -> list[dict]:
        rows = [{"from_id": u, "role": r, "active": self.active[u]} for u, r in self.roles.items() if u in user_ids or r == "OWNER"]
        self.active = {"a": False, "b": True, "c": True}
        return rows

    async def fetchval(self, sql: str, *args: object) -> int:
        return sum(r == "OWNER" and self.active[u] for u, r in self.roles.items())


async def test_the_owner_count_and_the_inactive_owners_come_from_one_read() -> None:
    accounts = _Accounts()

    async def run(fn: Callable[[_Accounts], Awaitable[dict]], transaction: str | None) -> dict:
        return await fn(accounts)

    provider = MagicMock(_q=AsyncMock(side_effect=run))
    with patch(ORG, return_value="org-1"):
        found = await PostgresGraphProvider.get_team_permissions_and_owner_count(provider, "t1", ["b", "c"])

    # Only "a" is counted, and "b" is named inactive: an owner is never both.
    assert (found["owner_count"], found["inactive_owners"]) == (1, ["b"])
    assert found["permissions"] == {"b": "OWNER", "c": "READER"}
