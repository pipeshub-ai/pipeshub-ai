# pyright: ignore-file

"""MariaDB against the connectors-simulator: the simulator writes the SQL of a server (and of its changes), this suite
runs it as root on a real MariaDB, and the oracle (``/_sim/mariadb/expected``) says what each account's sync holds."""

from __future__ import annotations

import os
from typing import Any

import pymysql
import pytest
from connectors.sql_sim_world import (  # noqa: F401 - sql_sim_people is a fixture of this suite
    Sim,
    SqlSimWorld,
    make_world_fixture,
    sim_at,
    sql_sim_people,
)
from pymysql.constants import CLIENT

DATABASE = "app_main"
SYNC_USER = "pipeshub_sync"


def run_as_root(script: str) -> None:
    """Runs a script of many statements on the simulated server."""
    conn = pymysql.connect(
        host=os.getenv("MARIADB_SIM_DB_HOST", "127.0.0.1"), port=int(os.getenv("MARIADB_SIM_DB_PORT", "3310")),
        user="root", password=os.getenv("MARIADB_SIM_ROOT_PASSWORD", "simroot"), charset="utf8mb4",
        client_flag=CLIENT.MULTI_STATEMENTS, autocommit=True, connect_timeout=30,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(script)
            while cur.nextset():
                pass
    finally:
        conn.close()


class MariaDBSimWorld(SqlSimWorld):
    connector_type = "MariaDB"

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.user = SYNC_USER

    def restore_source(self) -> None:
        self.sim.call("POST", "/_sim/reset")
        dump = self.sim.http.get(f"{self.sim.base_url}/_sim/mariadb/dump.sql", timeout=self.sim.timeout)
        dump.raise_for_status()
        run_as_root(dump.content.decode("utf-8"))

    def password(self, user: str) -> str:
        accounts = self.sim.call("GET", "/_sim/mariadb/accounts")["accounts"]
        return next(a for a in accounts if a["user"] == user)["password"]

    def auth(self, *, user: str = SYNC_USER, **overrides: Any) -> dict[str, Any]:
        self.user = user
        return {"host": os.getenv("MARIADB_SIM_CONNECTOR_HOST", "mariadb-sim-db"),
                "port": int(os.getenv("MARIADB_SIM_CONNECTOR_PORT", "3306")), "database": DATABASE,
                "username": user, "password": self.password(user), **overrides}

    def oracle(self) -> dict[str, Any]:
        return self.sim.call("GET", "/_sim/mariadb/expected", user=self.user, database=DATABASE)

    def expected(self, *, tables: list[str] | None = None, tables_op: str = "in") -> dict[str, Any]:
        records = [r for r in self.oracle()["records"]
                   if not tables or (r["id"] in tables) == (tables_op == "in")]
        return {"SQL_TABLE": {r["id"] for r in records},
                "SQL_COLUMN": {c["id"] for r in records for c in r["columns"]},
                "groups": {DATABASE}}

    def advance(self, kind: str, count: int = 1) -> list[dict[str, Any]]:
        """``count`` seeded changes of one kind, applied to the server; what changed."""
        done = self.sim.call("POST", "/_sim/mariadb/clock/advance", kinds=kind, count=count, apply="false")
        assert done.get("sql"), f"the simulator made no {kind} change: {done}"
        run_as_root("\n".join(done["sql"]))
        return done["changes"]


@pytest.fixture(scope="session")
def mariadb_sim() -> Sim:
    return sim_at("MARIADB_SIM_URL")


mariadb_world = make_world_fixture(MariaDBSimWorld, "mariadb_sim")
