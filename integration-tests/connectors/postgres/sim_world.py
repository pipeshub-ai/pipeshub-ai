# pyright: ignore-file

"""PostgreSQL against the connectors-simulator: the simulator fills and changes a real server from its model and says
what each role's sync must hold (``/_sim/postgres/expected``)."""

from __future__ import annotations

import os
import time
from typing import Any

import pytest
from connectors.sql_sim_world import (  # noqa: F401 - sql_sim_people is a fixture of this suite
    Sim,
    SqlSimWorld,
    make_world_fixture,
    sim_at,
    sql_sim_people,
)

DATABASE = "simdb"
SYNC_ROLE = "pipeshub_sync"


class PostgresSimWorld(SqlSimWorld):
    connector_type = "PostgreSQL"

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.role = SYNC_ROLE

    def tolerated(self, problem: dict[str, Any]) -> bool:
        # An incremental sync also stores tables of schemas the role has no USAGE on, which a full sync does not
        # (TC-PGSIM-SYNC-005).
        if problem["type"] not in ("STALE", "OUT_OF_SCOPE"):
            return False
        extra = self.oracle()["incrementalOnly"]
        schemas = {t.split(".", 1)[0] for t in extra}
        ext = problem["id"].removeprefix(f"{DATABASE}.")
        return ext in schemas or any(ext == t or ext.startswith(f"{t}.") for t in extra)

    def restore_source(self) -> None:
        self.sim.call("POST", "/_sim/reset")
        self.sim.call("POST", "/_sim/postgres/load")
        deadline = time.monotonic() + 600
        while (state := self.sim.call("GET", "/_sim/postgres/load"))["status"] == "running":
            assert time.monotonic() < deadline, "the simulator's load never finished"
            time.sleep(1)
        assert state["status"] == "done", f"loading the server failed: {state}"

    def password(self, role: str) -> str:
        return next(r for r in self.sim.call("GET", "/_sim/postgres/roles")["roles"] if r["name"] == role)["password"]

    def auth(self, *, role: str = SYNC_ROLE, **overrides: Any) -> dict[str, Any]:
        self.role = role
        return {"host": os.getenv("POSTGRES_SIM_CONNECTOR_HOST", "postgres-sim-db"),
                "port": int(os.getenv("POSTGRES_SIM_CONNECTOR_PORT", "5432")), "database": DATABASE,
                "username": role, "password": self.password(role), **overrides}

    def oracle(self, **params: Any) -> dict[str, Any]:
        asked = {k: ",".join(v) if isinstance(v, list) else v for k, v in params.items()}
        return self.sim.call("GET", "/_sim/postgres/expected", **{"role": self.role, **asked})

    def expected(self, **scope: Any) -> dict[str, Any]:
        answer = self.oracle(**scope)
        return {"SQL_TABLE": {t["fqn"] for t in answer["tables"]},
                "SQL_COLUMN": {c for t in answer["tables"] for c in t["columnIds"]},
                "groups": {answer["database"], *answer["schemaGroupIds"]}}

    def advance(self, kind: str, *, draws: int = 60) -> list[dict[str, Any]]:
        """Seeded changes of one kind, applied to the server, until one changes what the sync role's oracle holds
        (a change lands on any table, many of which the role cannot see); what changed."""
        if kind == "rows_updated":  # the oracle keeps no row values, so it cannot show one landing: draw several
            return self.sim.call("POST", "/_sim/postgres/clock/advance", kinds=kind, count=12)["changes"]
        before = self.oracle()
        made: list[dict[str, Any]] = []
        for _ in range(draws):
            made += self.sim.call("POST", "/_sim/postgres/clock/advance", kinds=kind, count=1).get("changes", [])
            if self.oracle() != before:
                return made
        raise AssertionError(f"{draws} draws of {kind} changed nothing the sync role sees: {made[-5:]}")


@pytest.fixture(scope="session")
def postgres_sim() -> Sim:
    return sim_at("POSTGRES_SIM_URL")


postgres_world = make_world_fixture(PostgresSimWorld, "postgres_sim")
