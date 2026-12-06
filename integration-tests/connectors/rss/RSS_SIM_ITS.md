# RSS connector against the RSS simulator: integration tests

The `rss_sim` suite (`rss_sim_test.py`, helpers in `../web/sim_world.py`) runs the real stack against the
connectors-simulator's `rss` source: 24 feeds (RSS 0.91 to 2.0, RDF, Atom; paged, redirected, broken and unreadable
ones) and a seeded change engine. The `rss` suites against `web-fixtures` are unchanged.

## Running it

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.web-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/rss_sim.env; set +a
pytest -m rss_sim -v
```

Every test resets the simulator before and after. About 12 min a graph database; CI runs it on connector shard 3.

## How a test decides

Record ids, titles, links, published times and feed groups must be those of `/_sim/rss/expected` for the same feeds
and article limit. Entries that leave a feed keep their records, so after changes the expectation is the union of
the snapshots synced. Access cases have 14 people open every record: a team connector is read by everyone in the
organisation, a personal one by its creator only.

## Cases

| Id | Guards |
| --- | --- |
| RSS-S01 | every readable feed kind and format |
| RSS-S02 | setup refuses unreadable feeds, names them and stores nothing |
| RSS-F01 | Max Articles Per Feed across RFC 5005 paging; lowering it removes nothing |
| RSS-F02 | Fetch Full Content off stops article requests |
| RSS-F03 | a feed taken out of the setting is deleted with its records; an added one is synced |
| RSS-A01, A03 | team: everyone opens everything, including a person who joins later; a removed account opens nothing |
| RSS-A02 | personal: only the creator opens it, the admin does not |
| RSS-I01, I02 | unchanged resync rewrites nothing; add, edit, retitle, relink, remove, moved feed: union kept, ids stable |
| RSS-R01 | full resync keeps record ids |
| RSS-X01 | feed 503 and 429, article 503, every feed 500: nothing removed or replaced; only the last fails the sync |
| RSS-N01, N02 | manual indexing and indexing on demand; automatic indexing |

## Not covered

Search (cases check the record endpoint), sync filters (the connector has none beyond its settings, covered above),
the failed-feeds notification (no notification reader here), conditional GET (the connector sends no validators).
