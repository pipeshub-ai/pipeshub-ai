"""The shipped PgBouncer pools fit the services that use them, and fit PostgreSQL.

Rules, not numbers: a process that can open more client connections than its login's server pool queues behind itself in
PgBouncer (transaction pooling) and is disconnected after query_wait_timeout; the pools must also fit under max_db_connections,
and that cap must leave PostgreSQL room for the connections that bypass PgBouncer.
"""

import configparser
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[5]
INI = REPO / "deployment/docker-compose/postgres/pgbouncer.ini"
ENTRYPOINT = REPO / "deployment/docker-compose/postgres/pg-entrypoint.sh"
RULES = REPO / "deployment/monitoring/prometheus/postgres.rules.yml"
NODE_DB_FILES = [
    REPO / "backend/nodejs/apps/src/libs/db/runtime-boot.ts",
    REPO / "backend/nodejs/apps/src/libs/repositories/doc-store.ts",
]
SLACK_BOT = REPO / "backend/nodejs/apps/src/integrations/slack-bot/src/index.ts"
# Connections that bypass PgBouncer: superuser_reserved_connections (3), one LISTEN session per process (PG_LISTEN_URL, about
# a dozen processes), migrations, backups and the metrics exporter.
DIRECT_RESERVE = 40


def _ini() -> configparser.ConfigParser:
    cp = configparser.ConfigParser(inline_comment_prefixes=(";",))
    cp.read_string(INI.read_text())
    return cp


def _pools() -> dict[str, int]:
    return {login: int(re.fullmatch(r"pool_size=(\d+)", v.strip()).group(1)) for login, v in _ini()["users"].items()}


def _node_default(var: str) -> int:
    """The largest default the Node API gives `var` (process.env.VAR ?? N) across its PostgreSQL pools."""
    found = [int(n) for f in NODE_DB_FILES for n in re.findall(rf"process\.env\.{var} \?\? (\d+)", f.read_text())]
    assert found, f"no default for {var} in {NODE_DB_FILES}"
    return max(found)


def test_the_node_login_has_a_server_pool_at_least_the_largest_node_client_pool() -> None:
    # Two Node processes use this login: the API and the Slack bot, which builds the same pool through initDocStore. A process
    # with more clients in transactions than server connections queues behind itself here and is dropped after
    # query_wait_timeout. Their sum (2 x 10 by default) may exceed the pool: the bot is mostly idle.
    assert "initDocStore(" in SLACK_BOT.read_text(), "the Slack bot no longer opens the node pool; revisit this rule"
    assert _pools()["pipeshub_node_login"] >= _node_default("PG_NODE_POOL_MAX")


def test_the_pools_fit_under_max_db_connections() -> None:
    assert sum(_pools().values()) <= int(_ini()["pgbouncer"]["max_db_connections"])


def test_max_db_connections_leaves_postgresql_room_for_direct_connections() -> None:
    # The cap is per database alias (an alias may set its own), and every alias here points at the same PostgreSQL server.
    pg_max = int(re.search(r"max_connections=\"\$\{PG_MAX_CONNECTIONS:-(\d+)\}\"", ENTRYPOINT.read_text()).group(1))
    ini = _ini()
    cap = int(ini["pgbouncer"]["max_db_connections"])
    caps = [int(m.group(1)) if (m := re.search(r"\bmax_db_connections=(\d+)", conn)) else cap for conn in ini["databases"].values()]
    assert sum(caps) + DIRECT_RESERVE <= pg_max


def test_the_server_pool_saturation_alert_can_fire() -> None:
    # The listed pools are all the server connections PgBouncer opens for the services; an alert set above their sum never fires.
    rule = re.search(r"alert: PgBouncerServerPoolSaturated\n.*?expr: >-\n(.+?)\n\s*for:", RULES.read_text(), re.S)
    assert rule, "PgBouncerServerPoolSaturated not found"
    expr = " ".join(rule.group(1).split())
    ini = _ini()
    cap = int(ini["pgbouncer"]["max_db_connections"])
    count = re.match(r'pgbouncer_databases_current_connections\{database!="pgbouncer"\} >= (\d+)', expr)
    share = re.search(r"pgbouncer_databases_max_connections > 0\) >= ([\d.]+)", expr)
    assert count or share, f"unrecognised expression: {expr}"
    threshold = int(count.group(1)) if count else float(share.group(1)) * cap
    total = sum(_pools().values())
    assert 0.8 * total <= threshold <= min(total, cap)
    # An alias with its own smaller cap never reaches the count, so the alert must also fire on its share of that cap.
    own_caps = [int(m.group(1)) for conn in ini["databases"].values() if (m := re.search(r"\bmax_db_connections=(\d+)", conn))]
    if any(c < threshold for c in own_caps):
        assert share and float(share.group(1)) <= 0.9, f"an alias capped below {threshold} can never fire: {expr}"
