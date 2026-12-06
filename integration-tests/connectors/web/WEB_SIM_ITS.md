# Web connector against the web simulator: integration tests

The `web_sim` suite (`web_sim_test.py`, shared helpers in `sim_world.py`) runs the real stack against the
connectors-simulator's `web` source: six generated sites with robots.txt variants, sitemaps, redirects, traps,
failing and oversized pages, and a seeded change engine. The `web` suite against `web-fixtures` is unchanged.

## Running it

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.web-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/web_sim.env; set +a
pytest -m web_sim -v
```

The image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` there). In CI it runs
on shard `connectors-10` (about 35 min a graph database). Every test resets the simulator before and after.

## How a test decides

The records in the graph (external id, folder placeholders included, failed pages marked FAILED) must be exactly
those of `/_sim/web/expected` for the same settings. Access cases then have 14 people (the admin and 13 ordinary
accounts) open every record. The connector grants nothing per record: a team connector is read by everyone in the
organisation, a personal one by its creator only.

## Cases

| Id | Guards |
| --- | --- |
| WEB-D01..D04 | whole sites: sitemaps and links, robots.txt 403, text sitemap with slash redirects, redirected robots.txt with a paged listing |
| WEB-D05 | robots.txt answering 500: nothing is crawled |
| WEB-E01 | edge catalogue: redirects and loops, noindex, canonical, 404/410, oversized, flaky, unicode, failed pages |
| WEB-E02, E03 | Respect robots.txt off; a session-id trap stops at the depth limit |
| WEB-F01..F11 | single page, depth, links only, sitemap only, stay in section, URL contains, ignore query parameters, follow external, file types (in, not in), largest file |
| WEB-F12 | Max Pages (folder placeholders do not count) |
| WEB-F13 | narrowing the file types on a synced connector removes them for everyone; widening brings them back |
| WEB-F14 | narrowing "URL contains" on a synced connector (strict xfail, known bug) |
| WEB-A01, A03 | team: everyone opens everything, including a person who joins later; a removed account opens nothing |
| WEB-A02 | personal: only the creator opens it, the admin does not |
| WEB-I01, I02 | unchanged resync rewrites nothing and uses conditional GET; add, edit, move, remove; removed pages go for everyone |
| WEB-R01 | full resync keeps record ids and picks up new pages |
| WEB-X01 | 503 on a page and 500 on the start page remove and rewrite nothing |
| WEB-N01, N02 | manual indexing and indexing on demand; Index Webpages / Documents / Images |

## Known bugs (strict xfail)

- WEB-F14: pages already stored that a narrower "Only save pages whose URL contains" leaves out are never removed
  when a kept page links to them: `_validate_attempt` drops them, the crawl loop still marks them visited, and
  `_was_reached` then keeps them from pruning (`web/connector.py`).

## Not covered

Search (cases check the record endpoint, the same access check), groups and per-record grants (the connector has
none), headless-browser rendering of script-built pages, crawl budgets (run time and stall limits), hanging pages.
