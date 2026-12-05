# pyright: ignore-file

"""Snowflake against the connectors-simulator: the SQL API of one generated account, answered under the account's
host name through a TLS front, and an oracle (``/_sim/snowflake/expected``) of what a user and role's sync holds."""

from __future__ import annotations

import os
from typing import Any

import pytest
from connectors.sql_sim_world import (  # noqa: F401 - sql_sim_people is a fixture of this suite
    Sim,
    SqlSimWorld,
    make_world_fixture,
    sim_at,
    sql_sim_people,
)

ACCOUNT = "simorg-simacct"
SYNC_USER = "SVC_PIPESHUB"
SYNC_ROLE = "PIPESHUB_READER"
WAREHOUSE = "COMPUTE_WH"


class SnowflakeSimWorld(SqlSimWorld):
    connector_type = "Snowflake"
    auth_type = "ACCESS_KEY"
    types = ("SQL_TABLE", "SQL_COLUMN", "SQL_VIEW", "FILE")

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.user, self.role = SYNC_USER, SYNC_ROLE

    def restore_source(self) -> None:
        self.sim.call("POST", "/_sim/reset")

    def pat(self, user: str, role_restriction: str | None = None) -> str:
        users = self.sim.call("GET", "/_sim/snowflake/keys", user=user)["users"]
        return next(p for p in users[0]["pats"] if p["role_restriction"] in (None, role_restriction))["secret"]

    def auth(self, *, user: str = SYNC_USER, role: str = SYNC_ROLE, **overrides: Any) -> dict[str, Any]:
        self.user, self.role = user, role
        return {"accountIdentifier": os.getenv("SNOWFLAKE_SIM_ACCOUNT", ACCOUNT), "patToken": self.pat(user, role),
                "warehouse": WAREHOUSE, "role": role, **overrides}

    def oracle(self, *, databases: list[str] | None = None, schemas: list[str] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"user": self.user, "role": self.role, "detail": "true"}
        if databases:
            params["database"] = databases
        if schemas:
            params["schema"] = schemas
        return self.sim.call("GET", "/_sim/snowflake/expected", **params)

    def expected(self, *, databases: list[str] | None = None, schemas: list[str] | None = None,
                 tables: list[str] | None = None, views: list[str] | None = None, stages: list[str] | None = None,
                 files: list[str] | None = None, without: tuple[str, ...] = ()) -> dict[str, Any]:
        """The database and schema ``in`` filters are the oracle's; the object ``in`` filters are applied here.
        ``without``: ids a ``not_in`` filter leaves out, with everything under them."""
        answer = self.oracle(databases=databases, schemas=schemas)

        def keep(kind: str, wanted: list[str] | None = None) -> set[str]:
            return {x for x in answer[kind] if (wanted is None or x in wanted)
                    and not any(x == w or x.startswith((f"{w}.", f"{w}/")) for w in without)}

        kept_stages = keep("stages", stages)
        kept_files = {f for f in keep("files", files) if any(f.startswith(f"{s}/") for s in kept_stages)}
        # The oracle counts the columns of every table it lists, so only when no table is filtered out here.
        counted = tables is None and not without
        return {"SQL_TABLE": keep("tables", tables), "SQL_VIEW": keep("views", views), "FILE": kept_files,
                "SQL_COLUMN": answer["counts"]["columns"] if counted else None,
                "groups": {*keep("databases"), *keep("schemas"), *kept_stages}}

    def tolerated(self, problem: dict[str, Any]) -> bool:
        # No stage file can be opened by anyone (TC-SFSIM-ACC-003). A file id is <stage>/<path>.
        return problem["type"] == "DENIED" and problem["id"] in self.expected()["FILE"]

    def advance(self, batch: int) -> dict[str, Any]:
        return self.sim.call("POST", "/_sim/snowflake/clock/advance", batch=batch)


@pytest.fixture(scope="session")
def snowflake_sim() -> Sim:
    return sim_at("SNOWFLAKE_SIM_URL")


snowflake_world = make_world_fixture(SnowflakeSimWorld, "snowflake_sim")
