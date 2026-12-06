# Confluence Cloud simulator integration tests (`confluence_sim`)

Who can open what in PipesHub, compared with Confluence Cloud as the connectors-simulator models it, for about
twenty people at once, through first sync, incremental syncs, filters, indexing settings and faults. They add to
`confluence_sim_changes_test.py`, `confluence_sim_faults_test.py` (restrictions, attachments, moves,
comments, trash, cut listings, quota; marker `confluence`) and `confluence_scenario_matrix_test.py`; those cases
are not repeated here. In CI they run on shard `connectors-12` and alone through a dispatch (`connectors: confluence_sim`). The 24 tests took 32 min of pytest time on Neo4j on a busy
shared dev machine.

## How a test decides

`confluence_sim_world.py` builds three spaces (open to all licensed users, to one group, to named people) through
the vendor API, gives named people named kinds of access, and after each sync has every probed person open every
record (`GET /api/v1/knowledgeBase/record/:id`). The answer is compared with `/_sim/confluence/access`. LEAK,
DENIED, MISSING, STALE, DUPLICATE and UNSETTLED fail the test. The connector's creator (the org admin, not on the
site) is linked to the account the connector signs in with, so they are expected to reach what it reaches.

## Running it

The suite has its own simulator service (`docker-compose.integration.confluence-sim.yml`, port 8108), because it
disables and deletes accounts. The image needs `/_sim/confluence/access` and pinned people (connectors-simulator
`sim/pinned-people`).

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.confluence-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/confluence_sim.env; set +a
pytest -m confluence_sim connectors/confluence
```

## Cases

| Test | Guards |
|---|---|
| CSIM-ACC-001 | First sync parity: group-only, direct-only, user and group restriction (inherited), no product access, guest, disabled, pinned people, sync account, creator, outsider |
| CSIM-ACC-002 | Space permission granted to a person and a group, then revoked (and one revoked that existed at first sync) |
| CSIM-ACC-003 | Group member added and removed |
| CSIM-ACC-004 | Page moved under a restricted page; new child of a restricted page |
| CSIM-ACC-005 | Accounts disabled after the first sync (group, direct grant, named on a restriction); one enabled again |
| CSIM-ACC-006 | Deleted account with its own space grant (known bug) |
| CSIM-ACC-007 | Deleted space |
| CSIM-ACC-008 | Disabled and out of every group (known bug) |
| CSIM-ACC-009 | Lost Confluence access while still named on a space (known gap) |
| CSIM-FIL-001 | Space keys: not_in, narrowed with in, widened |
| CSIM-FIL-002 | Page ids (with subtree) and blog post ids, in and not_in, cleared |
| CSIM-FIL-003 | Created and modified date filters, before and after |
| CSIM-IDX-001 | Manual indexing: synced, openable, not queued |
| CSIM-IDX-002 | Pages, blog posts or page attachments not indexed |
| CSIM-IDX-003 | Manual indexing of view-restricted pages (known bug) |
| CSIM-RES-001 | Full resync keeps record ids, picks up an unseen page, drops a trashed one |
| CSIM-EDGE-001 | 401 mid-sync; 503 on space permissions, group members, user search; 500 on the group list |
| CSIM-EDGE-002 | Over 100 space permission rows, over 50 pages, 30 attachments on a page |

## Known bugs (strict xfail)

- **ACC-006**: a deleted account keeps its own space grants: no group and no e-mail, and the user search still
  lists its accountId, so the stored user is never withdrawn. Not verified on a real site.
- **ACC-008**: a disabled account that is out of every group keeps its own space grants. Account status is read only
  from group member lists (`confluence_cloud/connector.py` `_fetch_group_members`, `_withdraw_inactive_app_users`).
- **ACC-009**: an active person without Confluence access keeps their own space grants. The connector expects the
  user search to leave them out (`_withdraw_users_gone_from_source`); the simulator lists them. Not verified on a
  real site.
- **IDX-003**: a view-restricted page is indexed although indexing is manual. Re-reading restrictions saves the
  record without the indexing setting (`_with_current_access`, `_save_with_access`).

## Not covered

Comment indexing switches (comments are blocks of their page, visible only with models), search and chat (records
are opened by id), duplicate e-mail addresses (Confluence Cloud accounts are unique by e-mail).
