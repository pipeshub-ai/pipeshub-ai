# MariaDB connector against the MariaDB simulator: integration tests

The `mariadb_sim` suite (`mariadb_sim_test.py`; markers `mariadb_sim`, `database_sim`) runs the real PipesHub stack
against a real MariaDB server filled and changed by the connectors-simulator's MariaDB simulator, which says what each
account's sync must hold. The existing `mariadb` suite keeps running against `mariadb-source`.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes, build the simulator image
(`docker build -t pipeshub/connectors-simulator:it .` in the connectors-simulator repository), then:

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.mariadb-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/mariadb_sim.env; set +a
pytest -m mariadb_sim -v
```

In CI it runs on shard `connectors-12` and alone through a dispatch (`connectors: mariadb_sim`). How a test decides:
`connectors/sql_sim_world.py` (see [POSTGRES_SIM_ITS.md](../postgres/POSTGRES_SIM_ITS.md#how-a-test-decides)).

## Cases

| Case | What it guards |
| --- | --- |
| ACC-001 | Fifteen people: creator only; two people and a team; everyone; taken back; after a full sync |
| ACC-002 | Records follow the account's privileges (database, table, column, role grants); locked, expired and role-less accounts |
| SYNC-001 | Rows inserted, updated, deleted, truncated: new revision, same record id |
| SYNC-002 | Column added, dropped, renamed, retyped; table renamed, moved out and in, swapped, dropped, created, re-created, new foreign key, new index |
| SYNC-003 | SELECT revoked on one table: its records go and stop opening |
| SYNC-004 | Full resync: same ids, a new table picked up, a dropped one gone |
| SYNC-005 | An account locked later changes nothing stored |
| FLT-001 | Tables filter `in` and `not_in`, and the filter options |
| FLT-002 | Changing the filter on a running connector: excluded go, included arrive, all still open |
| IDX-001 | Manual indexing leaves records unindexed until asked for one |
| IDX-002 | "Index Tables" off syncs without indexing; on, tables are queued |
| CON-001 | Odd names, partitions, latin1, binary values, a value over the 8 MiB cap, empty table, row limit |
| CON-002 | A table with an invisible column can be read (strict xfail) |
| CON-003 | A 1000-column table can be read (strict xfail) |

All ids are `TC-MDBSIM-...` in the code.

## Not covered

Restore (MariaDB has none), rate limits and token expiry (a database protocol has neither), TLS accounts, and a server
restart (InnoDB's UPDATE_TIME goes empty).
