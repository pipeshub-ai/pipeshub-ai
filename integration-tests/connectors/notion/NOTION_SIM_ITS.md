# Notion connector against the Notion simulator: who sees what

The `notion_sim` suite (`notion_sim_*_test.py`, marker `notion_sim`) runs the real PipesHub stack against the
connectors-simulator's Notion simulator (the `notion-sim` service of the `notion-sim` profile) and asks, for 15 or
more people, whether each opens in PipesHub exactly what the connector's access mode lets them read. The other
Notion suite (`notion_integration_test.py`) checks the graph, the content, streaming and the indexing filters as
the connector's own account; this one checks people.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes, start the stack with the
`notion-sim` profile, then:

```bash
cd integration-tests
set -a; . connectors/notion_sim.env; set +a
pytest -m notion_sim -v
```

`NOTION_SIM_URL` is the simulator's published port (its control API, `/_sim/notion/...`, and Notion's API). The
connector reaches it through `NOTION_API_BASE_URL` in the app container. The suite needs a simulator with the
access model (`/_sim/notion/access`, `/members`, `/pats`); an older one makes it skip. Optional settings:
`NOTION_SIM_EXTRA_USERS` and `NOTION_SIM_EXTRA_PASSWORD` (existing accounts of members of the simulated workspace,
probed too), `NOTION_SIM_SYNC_TIMEOUT_SEC`, `NOTION_SIM_SETTLE_TIMEOUT_SEC`, `NOTION_SIM_KEEP_CONNECTOR=1`.
`NOTION_SIM_LONG=1` also runs the slow cases (TC-NSIM-ACC-004, ACC-005, EDGE-002); the nightly (shard `connectors-3`) leaves them
out and a dispatch of `notion_sim` runs them. All 14 took 78 minutes on one Neo4j leg of a shared dev stack.

## How a test decides

`notion_sim_world.py`. Each test builds its own tree at the workspace level: an open teamspace (a nested chain,
a private page, a page shared with a guest, a database with a restricted row), a closed teamspace for two members
(a page shared with a guest), a private teamspace (a published page) and a teamspace not shared with the
connector's integration (one page under it shared directly). It adds its people to the workspace (members, guests,
a removed member, a member with no PipesHub account) and creates a connector over its own integration.

- Workspace mode, the connector's model: every member `/v1/users` lists reads every page and data source shared
  with the integration; guests, removed people and outsiders read nothing. Notion's API says nothing about who
  else reads a page, so this mode over-shares what Notion restricts and under-shares to guests by design;
  TC-NSIM-ACC-001 logs that gap against the simulator's own readers.
- Per-user mode, Notion's model: each person who connected their own account (a personal access token) reads
  what Notion lets them read (`/_sim/notion/access`), including pages the integration was never given. Guests
  cannot make a token and read nothing. While a per-user test runs, every other workspace-level page of the
  simulator is restricted, so a token lists only the test's tree (the connector reads three requests a second).

After a sync every probed person opens every live page and data source record of the connector. LEAK, DENIED,
MISSING, STALE, DUPLICATE and UNSETTLED fail the test after a settle window. Each check logs, per person, how many
records they opened next to the model's count.

## Cases

| ID | File | What it guards |
| --- | --- | --- |
| TC-NSIM-ACC-001 | `notion_sim_access_test.py` | Workspace mode, first sync: members everything shared, guests, removed people and outsiders nothing; unshared teamspace not synced, a page shared directly inside it synced |
| TC-NSIM-ACC-002 | `notion_sim_access_test.py` | Workspace mode: a member removed loses everything, a guest made a member and a returning member gain everything |
| TC-NSIM-ACC-003 | `notion_sim_access_test.py` | Per-user mode, first sync: closed and private teamspaces, private pages, a restricted row, a published page, pages outside the integration's share; unconnected members, guests and outsiders nothing |
| TC-NSIM-ACC-004 | `notion_sim_access_test.py` | Per-user: grants on a page reach its subtree, revokes take them away, a page made private stops inheriting, a page moved into the closed teamspace takes its readers |
| TC-NSIM-ACC-005 | `notion_sim_access_test.py` | Per-user: a member removed from the workspace and a member whose token is revoked lose everything; one who connects later gains what they read |
| TC-NSIM-INC-001 | `notion_sim_sync_test.py` | New nested pages and a row, an edit and a rename on one incremental sync; same record ids |
| TC-NSIM-INC-002 | `notion_sim_sync_test.py` | Moves between teamspaces: within the share (same records), out of it (served to nobody), into it (arrives) |
| TC-NSIM-INC-003 | `notion_sim_sync_test.py` | A subtree, a row and a database trashed, then restored |
| TC-NSIM-INC-004 | `notion_sim_sync_test.py` | A teamspace unshared from the integration |
| TC-NSIM-RES-001 | `notion_sim_sync_test.py` | Full resync: same record ids, a teamspace shared after the first sync picked up, a trashed page dropped |
| TC-NSIM-IDX-001 | `notion_sim_sync_test.py` | Manual indexing: synced, not queued; indexing one record on demand queues only it |
| TC-NSIM-EDGE-001 | `notion_sim_sync_test.py` | 429s on search and 503s on block children during the first sync |
| TC-NSIM-EDGE-002 | `notion_sim_sync_test.py` | More than one search page and one block-children page, Unicode, RTL and emoji titles |
| TC-NSIM-EDGE-003 | `notion_sim_sync_test.py` | The connector's token revoked: the sync fails, nothing is lost, nobody's access changes; restored, it syncs |

## Not covered here

Sync filters: the Notion connector has none (what it syncs is what is shared with its integration, which the
cases above change). The per-type indexing filters (pages, databases, files), content, streaming, comments and
files are `notion_integration_test.py`'s. Notion keeps e-mails in lower case and has one account per e-mail, so
duplicate and case-different addresses cannot occur. OAuth sign-in as the connector's owner is
`notion_oauth_shadow_access_test.py`'s.
