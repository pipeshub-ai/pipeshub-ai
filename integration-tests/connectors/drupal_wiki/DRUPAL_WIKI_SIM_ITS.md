# Drupal Wiki connector against the Drupal Wiki simulator: integration tests

The `drupal_wiki_sim` suite (`drupal_wiki_sim_*_test.py`, marker `drupal_wiki_sim`) runs the real PipesHub stack
against the connectors-simulator's Drupal Wiki simulator (`connsim serve drupalwiki`: REST API v1 and the two queries
of the internal GraphQL API the connector reads). It checks that every person opens in PipesHub exactly the pages and
attachments the wiki lets them read, through first sync, incremental and full syncs, filters, indexing settings and
failures. There is no live Drupal Wiki suite.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.drupalwiki-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/drupal_wiki_sim.env; set +a
pytest -m drupal_wiki_sim -v
```

The `drupalwiki-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with `connsim/sources/drupalwiki`). It generates a small wiki from a fixed seed at start; each
test resets it (`POST /_sim/reset`) and changes it with `POST /_sim/drupalwiki/mutate`. The connector reaches it as
`http://drupalwiki-sim` (a private address, allowed for a self-hosted source unless PIPESHUB_BLOCK_PRIVATE_ADDRESSES is
on); the tests drive its control API on `127.0.0.1:8108`. In CI it runs on shard `connectors-3` and alone through a dispatch (`connectors: drupal_wiki_sim`).

## How a test decides

`sim_world.py`: about 18 people are probed, chosen from the wiki by rule (the sync account, direct and group-only
members of protected spaces, people holding a role without Reader, blocked people, the e-mail of an account whose
blocked old account holds roles, people in no protected space, someone who is nobody in the wiki). Each is a PipesHub
account with that e-mail and opens every record of the connector. That must match the oracle
(`/_sim/drupalwiki/expected`): LEAK, DENIED, MISSING, STALE, DUPLICATE, SPACE (a synced space without a record
group), UNSETTLED and SIM_GAP (a request the simulator does not model) fail the test. Known differences have types of
their own (`KNOWN` in `sim_world.py`, each with file:line) and are allowed, and a strict xfail test requires each gone.

## Cases

| ID | What it guards |
| --- | --- |
| TC-DWSIM-ACL-001 | First sync of the whole wiki (23 spaces with every edge case: deep and wide trees, a space of exactly one listing page with a page of exactly 100 attachments, odd titles, empty and member-less spaces, groups-only and no-Reader spaces, public, system and personal spaces, the trash): parity for every person |
| TC-DWSIM-ACL-002 | A Reader role given on a protected space, then taken away (incremental) |
| TC-DWSIM-ACL-003 | A group given Reader; a member joins it, leaves it; the group is deleted (incremental) |
| TC-DWSIM-ACL-004 | A protected space opened, then made protected again |
| TC-DWSIM-ACL-005 | A reader of a protected space blocked, then unblocked |
| TC-DWSIM-ACL-006 | A reader's e-mail changed in the wiki |
| TC-DWSIM-ACL-K01 | strict xfail: a role without Reader reads a protected space (LEAK_MEMBER_NOT_READER) |
| TC-DWSIM-ACL-K02 | strict xfail: an account replaced by a new one with the same e-mail inherits the old roles (LEAK_SAME_EMAIL) |
| TC-DWSIM-ACL-K03 | strict xfail: a page shared into another space is refused to that space's readers (DENIED_SHARE) |
| TC-DWSIM-ACL-K04 | strict xfail: a blocked or deleted wiki user still reads every open space (LEAK_BLOCKED) |
| TC-DWSIM-SYNC-001 | New pages (one under a parent), edited, renamed, new and replaced attachment: one incremental sync |
| TC-DWSIM-SYNC-002 | A move into a protected space on a wiki whose move stamps lastModified: incremental moves the access |
| TC-DWSIM-SYNC-003 | A move, a page deleted, a space deleted: the full sync makes access right |
| TC-DWSIM-SYNC-004 | Full resync: same record ids, nothing lost, a backdated page the incremental sync cannot see picked up |
| TC-DWSIM-SYNC-005 | A page trashed (trash extension on; hidden, or listed in the trash space) and restored: right after each full sync |
| TC-DWSIM-SYNC-K01 | strict xfail: a move that leaves lastModified alone is not seen by the incremental sync |
| TC-DWSIM-SYNC-K02 | strict xfail: a deleted page and attachment stay readable until a full sync |
| TC-DWSIM-SYNC-K03 | strict xfail: a page restored from the trash stays unreadable until a full sync |
| TC-DWSIM-FLT-001 | Spaces In, changed to Not in |
| TC-DWSIM-FLT-002 | Attachment types In, changed to Not in |
| TC-DWSIM-IDX-001 | Manual indexing; one record indexed on demand |
| TC-DWSIM-IDX-002 | Indexing off for pages, then for attachments |
| TC-DWSIM-FAIL-001 | 429 with Retry-After (the wiki's request budget spent) |
| TC-DWSIM-FAIL-002 | Transient 503 on page listings and the member query |
| TC-DWSIM-FAIL-003 | One space's listing failing through a full sync: nothing dropped, recovered afterwards |
| TC-DWSIM-FAIL-004 | The wiki starts refusing the GraphQL member query: stored access kept, nobody gains any |
| TC-DWSIM-FAIL-005 | Listing pages capped at 20 while the connector asks for 100 (wide and deep spaces) |
| TC-DWSIM-FAIL-006 | The token revoked (401, or the live wiki's 400/403 HTML answer): nothing lost or opened to anyone else, the run not recorded as a success (the live answer: strict xfail) |
| TC-DWSIM-FAIL-K01 | strict xfail: the listing cap applied to a page of 100 attachments loses all but the first page of them |

## Not covered here

The connector has no date filter and no realtime path. Workflow drafts (a page whose Live revision differs from its
newest), edit locks, the attachment download redirect and the connection test's GraphQL probe are the simulator
harness's (`harness/drupalwiki/`).
